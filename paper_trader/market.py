"""Live market state for pump.fun coins: bonding curve first, PumpSwap pool after graduation."""
from __future__ import annotations

import logging
import time

from .pump import (
    PUMP_AMM_PROGRAM,
    POOL_BASE_MINT_OFFSET,
    POOL_QUOTE_MINT_OFFSET,
    WSOL_MINT,
    Curve,
    Market,
    Pool,
    b64,
    bonding_curve_pda,
    market_from_curve,
    market_from_pool,
    parse_curve,
    parse_pool,
)
from .rpc import Rpc, RpcError

log = logging.getLogger(__name__)


def _token_amount(acc: dict | None) -> int | None:
    try:
        return int(acc["data"]["parsed"]["info"]["tokenAmount"]["amount"])
    except (TypeError, KeyError, ValueError):
        return None


class MarketData:
    def __init__(self, rpc: Rpc, clock=time.time):
        self.rpc = rpc
        self.clock = clock
        self._pools: dict[str, tuple[Pool | None, float]] = {}

    async def curve(self, mint: str) -> Curve | None:
        acc = await self.rpc.get_account(bonding_curve_pda(mint))
        if not acc:
            return None
        try:
            return parse_curve(b64(acc["data"]))
        except ValueError:
            return None

    async def pool(self, mint: str) -> Pool | None:
        cached = self._pools.get(mint)
        if cached and (cached[0] is not None or self.clock() - cached[1] < 300):
            return cached[0]
        try:
            accs = await self.rpc.get_program_accounts(
                PUMP_AMM_PROGRAM,
                [
                    {"memcmp": {"offset": POOL_BASE_MINT_OFFSET, "bytes": mint}},
                    {"memcmp": {"offset": POOL_QUOTE_MINT_OFFSET, "bytes": WSOL_MINT}},
                ],
            )
        except RpcError as e:
            log.warning("pool lookup failed for %s: %s", mint, e)
            return None
        best, best_q = None, -1
        for a in accs:
            try:
                p = parse_pool(a["pubkey"], b64(a["account"]["data"]))
            except ValueError:
                continue
            vaults = await self.rpc.get_accounts([p.quote_vault], encoding="jsonParsed")
            q = _token_amount(vaults[0]) or 0
            if q > best_q:
                best, best_q = p, q
        self._pools[mint] = (best, self.clock())
        return best

    async def pool_market(self, mint: str) -> Market | None:
        p = await self.pool(mint)
        if not p:
            return None
        base, quote = await self.rpc.get_accounts([p.base_vault, p.quote_vault], encoding="jsonParsed")
        b, q = _token_amount(base), _token_amount(quote)
        if b is None or q is None:
            return None
        return market_from_pool(b, q, p, self.clock())

    async def get_many(self, mints: list[str]) -> dict[str, Market | None]:
        """One batched call for all curves; graduated coins fall through to their pool."""
        out: dict[str, Market | None] = {}
        if not mints:
            return out
        accs = await self.rpc.get_accounts([bonding_curve_pda(m) for m in mints])
        now = self.clock()
        for mint, acc in zip(mints, accs):
            curve = None
            if acc:
                try:
                    curve = parse_curve(b64(acc["data"]))
                except ValueError:
                    curve = None
            if curve and not curve.sol_quoted:
                out[mint] = None  # non-SOL quote: unsupported in the MVP
            elif curve and not curve.complete:
                out[mint] = market_from_curve(curve, now)
            else:
                out[mint] = await self.pool_market(mint)
        return out

    async def get(self, mint: str) -> Market | None:
        return (await self.get_many([mint]))[mint]
