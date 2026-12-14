"""Watch tracked wallets: websocket logsSubscribe for speed, slow polling as a safety net."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import websockets

from .config import Config
from .db import DB
from .parser import parse_trades
from .rpc import Rpc, RpcError

log = logging.getLogger(__name__)


class Watcher:
    def __init__(self, cfg: Config, db: DB, rpc: Rpc, on_trade, clock=time.time, ws_connect=websockets.connect):
        self.cfg, self.db, self.rpc = cfg, db, rpc
        self.on_trade = on_trade  # async (Trade, detected_at) -> None
        self.clock = clock
        self.ws_connect = ws_connect
        self.queue: asyncio.Queue[tuple[str, str, float]] = asyncio.Queue()
        self._inflight: set[str] = set()

    @staticmethod
    def _key(sig: str, wallet: str) -> str:
        return f"{sig}:{wallet}"

    def _is_seen(self, sig: str, wallet: str) -> bool:
        return self.db.one("SELECT 1 FROM seen_sigs WHERE signature=?", (self._key(sig, wallet),)) is not None

    def enqueue(self, sig: str, wallet: str) -> None:
        k = self._key(sig, wallet)
        if k in self._inflight or self._is_seen(sig, wallet):
            return
        self._inflight.add(k)
        self.queue.put_nowait((sig, wallet, self.clock()))

    async def baseline(self) -> None:
        """Mark each wallet's recent history as seen so we only act on NEW trades."""
        for w in self.cfg.wallets:
            try:
                for s in await self.rpc.get_signatures(w.address, limit=25):
                    self.db.mark_seen(self._key(s["signature"], w.address), w.address, self.clock())
            except RpcError as e:
                log.warning("baseline failed for %s: %s", w.address, e)

    async def run(self) -> None:
        await asyncio.gather(self._ws_loop(), self._poll_loop(), self._worker())

    async def _ws_loop(self) -> None:
        if not self.cfg.rpc.ws_url:
            log.warning("no ws_url: polling only")
            return
        backoff = 1
        while True:
            try:
                async with self.ws_connect(self.cfg.rpc.ws_url, ping_interval=20, max_size=2**22) as ws:
                    pending: dict[int, str] = {}
                    subs: dict[int, str] = {}
                    for i, w in enumerate(self.cfg.wallets, start=1):
                        pending[i] = w.address
                        await ws.send(json.dumps({
                            "jsonrpc": "2.0", "id": i, "method": "logsSubscribe",
                            "params": [{"mentions": [w.address]}, {"commitment": "confirmed"}],
                        }))
                    log.info("websocket connected, subscribing to %d wallets", len(pending))
                    backoff = 1
                    async for raw in ws:
                        msg = json.loads(raw)
                        if "id" in msg and msg.get("id") in pending:
                            if "result" in msg:
                                subs[msg["result"]] = pending.pop(msg["id"])
                            else:
                                log.warning("subscribe failed: %s", msg.get("error"))
                            continue
                        if msg.get("method") != "logsNotification":
                            continue
                        p = msg["params"]
                        wallet = subs.get(p["subscription"])
                        val = p["result"]["value"]
                        if wallet and val.get("err") is None:
                            self.enqueue(val["signature"], wallet)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network errors of all kinds: reconnect
                log.warning("websocket dropped (%s), reconnecting in %ss", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.rpc.poll_fallback_seconds)
            await self.poll_once()

    async def poll_once(self) -> None:
        for w in self.cfg.wallets:
            try:
                sigs = await self.rpc.get_signatures(w.address, limit=25)
            except RpcError as e:
                log.warning("poll failed for %s: %s", w.address, e)
                continue
            for s in reversed(sigs):
                if s.get("err") is None:
                    self.enqueue(s["signature"], w.address)

    async def _worker(self) -> None:
        while True:
            sig, wallet, detected_at = await self.queue.get()
            try:
                await self.process(sig, wallet, detected_at)
            except Exception:
                log.exception("failed processing %s", sig)
            finally:
                self._inflight.discard(self._key(sig, wallet))

    async def process(self, sig: str, wallet: str, detected_at: float) -> None:
        tx = None
        for _ in range(6):  # confirmed txs can take a moment to be served
            tx = await self.rpc.get_transaction(sig)
            if tx:
                break
            await asyncio.sleep(1)
        if not tx:
            return  # not marked seen: the poller will retry it
        self.db.mark_seen(self._key(sig, wallet), wallet, self.clock())
        for t in parse_trades(tx, wallet, sig):
            await self.on_trade(t, detected_at)
