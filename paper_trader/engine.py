"""Paper trading engine.

Every signal opens one paper position per (delay x exit strategy). Fills are computed from
the coin's real on-chain reserves at the moment the fill happens, with fees, bot fee and a
priority fee on both sides. Nothing here signs or sends a transaction.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from .config import PaperCfg
from .db import DB
from .market import MarketData
from .pump import LAMPORTS, Market

log = logging.getLogger(__name__)


@dataclass
class Fill:
    sol: float  # cost (entry) or proceeds (exit), all fees included
    tokens: int


class Costs:
    def __init__(self, cfg: PaperCfg):
        self.cfg = cfg

    def fee_bps(self, venue: str) -> int:
        return (self.cfg.curve_fee_bps if venue == "pump_curve" else self.cfg.pool_fee_bps) + self.cfg.bot_fee_bps

    def buy(self, m: Market, size_sol: float) -> Fill:
        gross = int(size_sol * LAMPORTS)
        net = gross - gross * self.fee_bps(m.venue) // 10_000
        tokens = m.buy(net)
        return Fill(sol=size_sol + self.cfg.priority_fee_sol, tokens=tokens)

    def sell(self, m: Market, tokens: int) -> Fill:
        gross = m.sell(tokens)
        net = gross - gross * self.fee_bps(m.venue) // 10_000
        return Fill(sol=max(net / LAMPORTS - self.cfg.priority_fee_sol, 0.0), tokens=tokens)


class PaperEngine:
    def __init__(self, cfg: PaperCfg, db: DB, market: MarketData, clock=time.time, on_close=None):
        self.cfg, self.db, self.market, self.clock = cfg, db, market, clock
        self.costs = Costs(cfg)
        self.on_close = on_close  # async callback(position_row)
        self._last_mark = 0.0

    # ---------- events ----------
    def open_signal(self, signal_id: int, mint: str, trigger_time: float) -> int:
        n = 0
        for d in self.cfg.delays_seconds:
            for s in self.cfg.strategies:
                self.db.x(
                    "INSERT INTO positions(signal_id, mint, delay_s, strategy, status, entry_due) VALUES (?,?,?,?,?,?)",
                    (signal_id, mint, d, s, "pending_entry", trigger_time + d),
                )
                n += 1
        return n

    def on_leader_sell(self, wallet: str, mint: str, block_time: float) -> int:
        rows = self.db.q(
            "SELECT p.id, p.delay_s, s.leaders FROM positions p JOIN signals s ON s.id=p.signal_id "
            "WHERE p.mint=? AND p.strategy='mirror' AND p.status='open'",
            (mint,),
        )
        n = 0
        for r in rows:
            if wallet in json.loads(r["leaders"]):
                self._schedule_exit(r["id"], block_time + r["delay_s"], "leader_sold")
                n += 1
        return n

    def _schedule_exit(self, pid: int, due: float, reason: str) -> None:
        self.db.x(
            "UPDATE positions SET status='pending_exit', exit_due=?, exit_reason=? WHERE id=? AND status='open'",
            (due, reason, pid),
        )

    # ---------- loop ----------
    async def tick(self) -> None:
        now = self.clock()
        entries = self.db.q("SELECT * FROM positions WHERE status='pending_entry' AND entry_due<=?", (now,))
        exits = self.db.q("SELECT * FROM positions WHERE status='pending_exit' AND exit_due<=?", (now,))
        marking = now - self._last_mark >= self.cfg.price_poll_seconds
        opens = self.db.q("SELECT * FROM positions WHERE status='open'") if marking else []
        mints = sorted({r["mint"] for r in [*entries, *exits, *opens]})
        if not mints:
            return
        markets = await self.market.get_many(mints)
        now = self.clock()
        if marking:
            self._last_mark = now
        for r in entries:
            self._fill_entry(r, markets.get(r["mint"]), now)
        for r in exits:
            await self._fill_exit(r, markets.get(r["mint"]), now)
        for r in opens:
            self._mark(r, markets.get(r["mint"]), now)

    def _fill_entry(self, r, m: Market | None, now: float) -> None:
        if m is None or m.base_reserves == 0:
            if now - r["entry_due"] > self.cfg.entry_give_up_seconds:
                self.db.x("UPDATE positions SET status='failed', exit_reason='no_market' WHERE id=?", (r["id"],))
            return
        f = self.costs.buy(m, self.cfg.size_sol)
        if f.tokens <= 0:
            self.db.x("UPDATE positions SET status='failed', exit_reason='no_tokens' WHERE id=?", (r["id"],))
            return
        value = self.costs.sell(m, f.tokens).sol
        self.db.x(
            "UPDATE positions SET status='open', entry_time=?, entry_venue=?, cost_sol=?, tokens=?, "
            "mark_value_sol=?, peak_value_sol=? WHERE id=?",
            (now, m.venue, f.sol, f.tokens, value, value, r["id"]),
        )
        if r["strategy"] == "mirror":
            # a leader may have sold before our paper entry landed
            sold = self.db.one(
                "SELECT MIN(t.block_time) AS t FROM trades t JOIN signals s ON s.id=? "
                "WHERE t.mint=? AND t.side='sell' AND t.block_time>=s.trigger_time "
                "AND EXISTS (SELECT 1 FROM json_each(s.leaders) j WHERE j.value=t.wallet)",
                (r["signal_id"], r["mint"]),
            )
            if sold and sold["t"] is not None:
                self._schedule_exit(r["id"], max(now, sold["t"] + r["delay_s"]), "leader_sold")

    def _mark(self, r, m: Market | None, now: float) -> None:
        if m is None:
            return
        value = self.costs.sell(m, r["tokens"]).sol
        peak = max(value, r["peak_value_sol"] or 0)
        self.db.x("UPDATE positions SET mark_value_sol=?, peak_value_sol=? WHERE id=?", (value, peak, r["id"]))
        held = now - r["entry_time"]
        ret = value / r["cost_sol"] - 1 if r["cost_sol"] else 0
        reason = None
        if held >= self.cfg.max_hold_minutes * 60:
            reason = "max_hold"
        elif r["strategy"] == "tp_sl":
            if ret * 100 >= self.cfg.take_profit_pct:
                reason = "take_profit"
            elif ret * 100 <= -self.cfg.stop_loss_pct:
                reason = "stop_loss"
        elif r["strategy"] == "time_stop" and held >= self.cfg.time_stop_minutes * 60:
            reason = "time_stop"
        if reason:
            # you react with the same delay you entered with
            self._schedule_exit(r["id"], now + r["delay_s"], reason)

    async def _fill_exit(self, r, m: Market | None, now: float) -> None:
        if m is None:
            if now - r["exit_due"] <= self.cfg.entry_give_up_seconds:
                return
            proceeds, reason = 0.0, (r["exit_reason"] or "") + "+no_market"
        else:
            proceeds, reason = self.costs.sell(m, r["tokens"]).sol, r["exit_reason"]
        self.db.x(
            "UPDATE positions SET status='closed', exit_time=?, exit_sol=?, pnl_sol=?, exit_reason=? WHERE id=?",
            (now, proceeds, proceeds - r["cost_sol"], reason, r["id"]),
        )
        if self.on_close:
            await self.on_close(self.db.one("SELECT * FROM positions WHERE id=?", (r["id"],)))
