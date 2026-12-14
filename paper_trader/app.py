"""Wires everything together: watcher -> trade log -> confluence -> filters -> paper engine -> alerts."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import time

from .config import Config
from .confluence import Confluence
from .db import DB
from .engine import PaperEngine
from .filters import SafetyFilters
from .market import MarketData
from .parser import Trade
from .relations import Relations
from .reports import text_report
from .rpc import Rpc
from .telegram import Telegram
from .watcher import Watcher

log = logging.getLogger(__name__)


def solscan(addr: str) -> str:
    return f"https://solscan.io/token/{addr}"


class App:
    def __init__(self, cfg: Config, rpc: Rpc | None = None, db: DB | None = None, telegram: Telegram | None = None,
                 clock=time.time, rugcheck_fn=None, ws_connect=None):
        self.cfg = cfg
        self.clock = clock
        self.db = db or DB(cfg.database)
        self.rpc = rpc or Rpc(cfg.rpc.http_url, cfg.rpc.max_rps)
        self.tg = telegram or Telegram(cfg.telegram)
        self.market = MarketData(self.rpc, clock)
        self.relations = Relations(cfg, self.db)
        self.confluence = Confluence(cfg.confluence, self.db, self.relations)
        kw = {"rugcheck_fn": rugcheck_fn} if rugcheck_fn else {}
        self.filters = SafetyFilters(self.rpc, self.market, cfg.filters, **kw)
        self.engine = PaperEngine(cfg.paper, self.db, self.market, clock, on_close=self._on_close)
        wkw = {"ws_connect": ws_connect} if ws_connect else {}
        self.watcher = Watcher(cfg, self.db, self.rpc, self.on_trade, clock, **wkw)
        self._tasks: set[asyncio.Task] = set()

    # ---------- event handlers ----------
    async def on_trade(self, t: Trade, detected_at: float) -> None:
        self.db.x(
            "INSERT OR IGNORE INTO trades(signature, slot, block_time, detected_at, wallet, mint, side, venue, "
            "token_amount, decimals, sol_amount) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (t.signature, t.slot, t.block_time, detected_at, t.wallet, t.mint, t.side, t.venue,
             t.token_amount, t.decimals, t.sol_amount),
        )
        lag = detected_at - t.block_time if t.block_time else 0
        if self.cfg.telegram.alert_wallet_trades:
            await self.tg.send(
                f"{'🟢 BUY' if t.side == 'buy' else '🔴 SELL'} {self.cfg.label(t.wallet)} "
                f"{t.sol_amount:.3f} SOL on <code>{t.mint}</code> ({t.venue}, seen {lag:.0f}s after block)"
            )
        if t.side == "sell":
            self.engine.on_leader_sell(t.wallet, t.mint, t.block_time)
            return
        sid = self.confluence.on_buy(t, detected_at)
        if sid:
            self.engine.open_signal(sid, t.mint, t.block_time)
            self._spawn(self._filter_signal(sid, t.mint))

    async def _filter_signal(self, sid: int, mint: str) -> None:
        res = await self.filters.run(mint)
        self.db.x("UPDATE signals SET filter_passed=?, filter_detail=? WHERE id=?",
                  (1 if res.passed else 0, json.dumps(res.to_dict()), sid))
        sig = self.db.one("SELECT * FROM signals WHERE id=?", (sid,))
        leaders = ", ".join(self.cfg.label(w) for w in json.loads(sig["leaders"]))
        verdict = "✅ PASSED filters" if res.passed else "⛔ FAILED filters"
        await self.tg.send(
            f"⚡ SIGNAL #{sid}: {leaders} bought <code>{mint}</code>\n{verdict}\n"
            f"<pre>{chr(10).join(res.summary_lines())}</pre>\n{solscan(mint)}\n"
            f"Paper positions opened at {', '.join(str(d) + 's' for d in self.cfg.paper.delays_seconds)} delay."
        )

    async def _on_close(self, p) -> None:
        if p["delay_s"] == self.cfg.report.headline_delay and p["strategy"] == self.cfg.report.headline_strategy:
            await self.tg.send(
                f"📄 Paper exit #{p['signal_id']} ({p['delay_s']}s, {p['strategy']}): {p['exit_reason']}, "
                f"PnL {p['pnl_sol']:+.4f} SOL on {p['cost_sol']:.3f} in"
            )

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---------- loops ----------
    async def engine_loop(self) -> None:
        while True:
            try:
                await self.engine.tick()
            except Exception:
                log.exception("engine tick failed")
            await asyncio.sleep(1)

    async def report_loop(self) -> None:
        last_day = None
        while True:
            now = dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc)
            if now.hour == self.cfg.telegram.daily_report_hour_utc and now.date() != last_day:
                last_day = now.date()
                await self.tg.send(text_report(self.db, self.cfg), pre=True)
            await asyncio.sleep(60)

    async def relations_loop(self) -> None:
        while True:
            try:
                await self.relations.refresh(self.rpc)
                for s in self.relations.linked_sets():
                    log.info("linked wallets (count as one vote): %s", [self.cfg.label(w) for w in s])
            except Exception:
                log.exception("relations refresh failed")
            await asyncio.sleep(86400)

    async def run(self) -> None:
        if not self.cfg.wallets:
            raise SystemExit("No wallets in config.yaml. Add the wallets you've vetted first.")
        log.info("baselining %d wallets", len(self.cfg.wallets))
        await self.watcher.baseline()
        await self.tg.send(f"🛰 Paper trader online. Watching {len(self.cfg.wallets)} wallets. Paper only: no real trades.")
        await asyncio.gather(self.watcher.run(), self.engine_loop(), self.report_loop(), self.relations_loop())
