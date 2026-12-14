"""Automated safety checks for a coin. Each check is pass / fail / unknown with the measured value."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass

from . import rugcheck
from .config import FilterCfg
from .market import MarketData
from .parser import token_gainers
from .pump import bonding_curve_pda
from .rpc import Rpc, RpcError

log = logging.getLogger(__name__)


@dataclass
class Check:
    name: str
    status: str  # pass | fail | unknown
    value: str = ""
    detail: str = ""


@dataclass
class FilterResult:
    mint: str
    checks: list[Check]
    passed: bool

    def to_dict(self) -> dict:
        return {"mint": self.mint, "passed": self.passed, "checks": [asdict(c) for c in self.checks]}

    def summary_lines(self) -> list[str]:
        icon = {"pass": "OK", "fail": "FAIL", "unknown": "??"}
        return [f"{icon[c.status]:>4}  {c.name}: {c.value} {c.detail}".rstrip() for c in self.checks]


class SafetyFilters:
    def __init__(self, rpc: Rpc, market: MarketData, cfg: FilterCfg, rugcheck_fn=rugcheck.summary):
        self.rpc, self.market, self.cfg = rpc, market, cfg
        self.rugcheck_fn = rugcheck_fn

    async def run(self, mint: str) -> FilterResult:
        checks: list[Check] = []
        curve = None
        supply = None
        try:
            curve = await self.market.curve(mint)
        except RpcError as e:
            log.warning("curve fetch failed %s: %s", mint, e)
        try:
            supply = await self.rpc.get_token_supply(mint)
        except (RpcError, KeyError, TypeError) as e:
            log.warning("supply fetch failed %s: %s", mint, e)

        checks += await self._authorities(mint)
        checks.append(await self._guard("Top 10 holders", self._top10(mint, supply)))
        checks.append(await self._guard("Dev holdings", self._dev(mint, curve, supply)))
        checks.append(await self._guard("Bundled buys", self._bundle(mint, curve, supply)))
        checks.append(await self._guard("Liquidity", self._liquidity(mint)))
        if self.cfg.rugcheck:
            checks.append(await self._guard("RugCheck", self._rugcheck(mint)))

        bad = {"fail", "unknown"} if self.cfg.unknown_fails else {"fail"}
        return FilterResult(mint, checks, passed=not any(c.status in bad for c in checks))

    async def _guard(self, name: str, coro) -> Check:
        try:
            return await coro
        except (RpcError, KeyError, TypeError, ValueError, asyncio.TimeoutError) as e:
            return Check(name, "unknown", detail=f"error: {e}"[:120])

    async def _authorities(self, mint: str) -> list[Check]:
        try:
            acc = await self.rpc.get_account(mint, encoding="jsonParsed")
            info = acc["data"]["parsed"]["info"]
        except (RpcError, KeyError, TypeError) as e:
            return [Check("Mint authority", "unknown", detail=str(e)[:80]), Check("Freeze authority", "unknown")]
        ma, fa = info.get("mintAuthority"), info.get("freezeAuthority")
        return [
            Check("Mint authority", "pass" if not ma else "fail", "revoked" if not ma else ma),
            Check("Freeze authority", "pass" if not fa else "fail", "revoked" if not fa else fa),
        ]

    async def _excluded_owners(self, mint: str) -> set[str]:
        ex = {bonding_curve_pda(mint)}
        p = await self.market.pool(mint) if self.market else None
        if p:
            ex.add(p.address)
        return ex

    async def _top10(self, mint: str, supply: int | None) -> Check:
        if not supply:
            return Check("Top 10 holders", "unknown", detail="no supply")
        largest = await self.rpc.get_largest_token_accounts(mint)
        accs = await self.rpc.get_accounts([a["address"] for a in largest], encoding="jsonParsed")
        excluded = await self._excluded_owners(mint)
        held = []
        for a, acc in zip(largest, accs):
            owner = ((acc or {}).get("data") or {}).get("parsed", {}).get("info", {}).get("owner")
            if owner in excluded:
                continue
            held.append(int(a["amount"]))
        pct = 100 * sum(sorted(held, reverse=True)[:10]) / supply
        ok = pct <= self.cfg.max_top10_pct
        return Check("Top 10 holders", "pass" if ok else "fail", f"{pct:.1f}%", f"(max {self.cfg.max_top10_pct:g}%, excl. curve/pool)")

    async def _dev(self, mint: str, curve, supply: int | None) -> Check:
        if not curve or not supply:
            return Check("Dev holdings", "unknown", detail="not a pump.fun coin or no supply")
        amt = await self.rpc.get_owner_token_amount(curve.creator, mint)
        pct = 100 * amt / supply
        ok = pct <= self.cfg.max_dev_pct
        return Check("Dev holdings", "pass" if ok else "fail", f"{pct:.1f}%", f"(max {self.cfg.max_dev_pct:g}%)")

    async def _bundle(self, mint: str, curve, supply: int | None) -> Check:
        if not curve or not supply:
            return Check("Bundled buys", "unknown", detail="not a pump.fun coin")
        pda = bonding_curve_pda(mint)
        sigs: list[dict] = []
        before = None
        reached_start = False
        for _ in range(5):
            page = await self.rpc.get_signatures(pda, limit=1000, before=before)
            sigs += page
            if len(page) < 1000:
                reached_start = True
                break
            before = page[-1]["signature"]
        if not sigs:
            return Check("Bundled buys", "unknown", detail="no history")
        create_slot = curve.created_at_slot or (min(s["slot"] for s in sigs) if reached_start else None)
        if create_slot is None:
            return Check("Bundled buys", "unknown", detail="too much history to find launch")
        early = [s for s in sigs if s["slot"] <= create_slot + self.cfg.bundle_slots and not s.get("err")]
        if not early and not reached_start:
            return Check("Bundled buys", "unknown", detail="launch txs beyond lookback")
        buyers: set[str] = set()
        for s in early[:40]:
            tx = await self.rpc.get_transaction(s["signature"])
            if tx:
                buyers |= set(token_gainers(tx, mint))
        buyers -= {pda, curve.creator}
        held = 0
        for w in list(buyers)[:15]:
            held += await self.rpc.get_owner_token_amount(w, mint)
        pct = 100 * held / supply
        fail = len(buyers) >= self.cfg.bundle_fail_wallets and pct >= self.cfg.bundle_fail_pct
        return Check(
            "Bundled buys",
            "fail" if fail else "pass",
            f"{len(buyers)} wallets in first {self.cfg.bundle_slots + 1} slots, still hold {pct:.1f}%",
        )

    async def _liquidity(self, mint: str) -> Check:
        m = await self.market.get(mint)
        if not m:
            return Check("Liquidity", "unknown", detail="no curve or pool found")
        sol = m.real_quote_reserves / 1e9
        ok = sol >= self.cfg.min_liquidity_sol
        return Check("Liquidity", "pass" if ok else "fail", f"{sol:.1f} SOL", f"({m.venue}, min {self.cfg.min_liquidity_sol:g})")

    async def _rugcheck(self, mint: str) -> Check:
        rep = await self.rugcheck_fn(mint)
        if not rep:
            return Check("RugCheck", "unknown", detail="no report")
        risks = rep.get("risks") or []
        bad = [r.get("name", "?") for r in risks if (r.get("level") or "").lower() in self.cfg.rugcheck_fail_levels]
        score = rep.get("score_normalised", rep.get("score"))
        if bad:
            return Check("RugCheck", "fail", f"score {score}", "; ".join(bad)[:120])
        return Check("RugCheck", "pass", f"score {score}", f"{len(risks)} minor risks" if risks else "")
