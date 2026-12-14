"""Confluence: fire a signal when enough INDEPENDENT tracked wallets buy the same coin."""
from __future__ import annotations

import json

from .config import ConfluenceCfg
from .db import DB
from .parser import Trade
from .relations import Relations


class Confluence:
    def __init__(self, cfg: ConfluenceCfg, db: DB, relations: Relations):
        self.cfg, self.db, self.rel = cfg, db, relations

    def on_buy(self, t: Trade, detected_at: float) -> int | None:
        """Returns a new signal id, or None."""
        if t.side != "buy" or t.sol_amount < self.cfg.min_buy_sol:
            return None
        if self.cfg.pump_only and t.venue not in ("pump_curve", "pumpswap"):
            return None
        if self.db.one("SELECT 1 FROM signals WHERE mint=?", (t.mint,)):
            return None
        since = t.block_time - self.cfg.window_minutes * 60
        rows = self.db.q(
            "SELECT wallet, MIN(block_time) AS first FROM trades WHERE mint=? AND side='buy' AND sol_amount>=? "
            "AND block_time>=? AND block_time<=? GROUP BY wallet ORDER BY first",
            (t.mint, self.cfg.min_buy_sol, since, t.block_time),
        )
        wallets = [r["wallet"] for r in rows]
        if t.wallet not in wallets:
            wallets.append(t.wallet)
        groups = {self.rel.group(w) for w in wallets}
        if len(groups) < self.cfg.min_wallets:
            return None
        return self.db.x(
            "INSERT INTO signals(mint, trigger_time, detected_at, leaders) VALUES (?,?,?,?)",
            (t.mint, t.block_time, detected_at, json.dumps(wallets)),
        )
