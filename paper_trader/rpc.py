"""Small async Solana JSON-RPC client with rate limiting and retries. Read-only."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)


class RpcError(Exception):
    pass


class RateLimiter:
    def __init__(self, rps: float):
        self.interval = 1.0 / max(rps, 0.1)
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.interval


class Rpc:
    def __init__(self, url: str, max_rps: float = 8.0, client: httpx.AsyncClient | None = None):
        if not url:
            raise ValueError("rpc.http_url is empty (set HELIUS_API_KEY in .env)")
        self.url = url
        self.client = client or httpx.AsyncClient(timeout=20)
        self.limiter = RateLimiter(max_rps)
        self.calls = 0
        self._id = 0

    async def call(self, method: str, params: list | None = None, retries: int = 4) -> Any:
        delay = 0.5
        for attempt in range(retries + 1):
            await self.limiter.wait()
            self._id += 1
            self.calls += 1
            try:
                r = await self.client.post(
                    self.url, json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or []}
                )
                if r.status_code == 429 or r.status_code >= 500:
                    raise RpcError(f"HTTP {r.status_code}")
                body = r.json()
                if "error" in body:
                    raise RpcError(f"{method}: {body['error']}")
                return body.get("result")
            except (httpx.HTTPError, RpcError, ValueError) as e:
                if attempt == retries:
                    raise RpcError(str(e)) from e
                log.debug("rpc %s failed (%s), retrying", method, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 8)

    # --- helpers ---
    async def get_transaction(self, sig: str) -> dict | None:
        return await self.call(
            "getTransaction",
            [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}],
        )

    async def get_signatures(self, address: str, limit: int = 1000, before: str | None = None, until: str | None = None) -> list[dict]:
        opts: dict = {"limit": limit, "commitment": "confirmed"}
        if before:
            opts["before"] = before
        if until:
            opts["until"] = until
        return await self.call("getSignaturesForAddress", [address, opts]) or []

    async def get_account(self, address: str, encoding: str = "base64") -> dict | None:
        res = await self.call("getAccountInfo", [address, {"encoding": encoding, "commitment": "confirmed"}])
        return (res or {}).get("value")

    async def get_accounts(self, addresses: list[str], encoding: str = "base64") -> list[dict | None]:
        out: list[dict | None] = []
        for i in range(0, len(addresses), 100):
            res = await self.call(
                "getMultipleAccounts", [addresses[i : i + 100], {"encoding": encoding, "commitment": "confirmed"}]
            )
            out.extend((res or {}).get("value") or [None] * len(addresses[i : i + 100]))
        return out

    async def get_token_supply(self, mint: str) -> int:
        res = await self.call("getTokenSupply", [mint])
        return int(res["value"]["amount"])

    async def get_largest_token_accounts(self, mint: str) -> list[dict]:
        res = await self.call("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
        return (res or {}).get("value") or []

    async def get_owner_token_amount(self, owner: str, mint: str) -> int:
        res = await self.call(
            "getTokenAccountsByOwner", [owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}]
        )
        total = 0
        for acc in (res or {}).get("value") or []:
            total += int(acc["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
        return total

    async def get_program_accounts(self, program: str, filters: list[dict]) -> list[dict]:
        return await self.call("getProgramAccounts", [program, {"encoding": "base64", "filters": filters}]) or []

    async def close(self) -> None:
        await self.client.aclose()
