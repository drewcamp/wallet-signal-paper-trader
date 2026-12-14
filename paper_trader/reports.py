"""PnL scorecards. Used by the CLI, the Telegram daily report and the dashboard."""
from __future__ import annotations

import json
from dataclasses import dataclass

from .config import Config
from .db import DB


@dataclass
class Score:
    delay_s: int
    strategy: str
    book: str  # "all signals" | "passed filters"
    closed: int
    open: int
    wins: int
    pnl_sol: float
    avg_win: float
    avg_loss: float
    max_drawdown: float
    avg_effective_delay: float

    @property
    def win_rate(self) -> float:
        return self.wins / self.closed if self.closed else 0.0


def _score(rows, delay, strategy, book) -> Score:
    closed = [r for r in rows if r["status"] == "closed"]
    closed.sort(key=lambda r: r["exit_time"])
    pnls = [r["pnl_sol"] for r in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    eq = peak = dd = 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    eff = [r["entry_time"] - (r["entry_due"] - r["delay_s"]) for r in rows if r["entry_time"]]
    return Score(
        delay, strategy, book,
        closed=len(closed),
        open=sum(1 for r in rows if r["status"] in ("open", "pending_exit")),
        wins=len(wins),
        pnl_sol=sum(pnls),
        avg_win=sum(wins) / len(wins) if wins else 0.0,
        avg_loss=sum(losses) / len(losses) if losses else 0.0,
        max_drawdown=dd,
        avg_effective_delay=sum(eff) / len(eff) if eff else 0.0,
    )


def scorecards(db: DB) -> list[Score]:
    rows = db.q(
        "SELECT p.*, s.filter_passed FROM positions p JOIN signals s ON s.id=p.signal_id WHERE p.status!='failed'"
    )
    out = []
    combos = sorted({(r["delay_s"], r["strategy"]) for r in rows})
    for d, st in combos:
        sub = [r for r in rows if r["delay_s"] == d and r["strategy"] == st]
        out.append(_score(sub, d, st, "all signals"))
        out.append(_score([r for r in sub if r["filter_passed"] == 1], d, st, "passed filters"))
    return out


def wallet_attribution(db: DB, cfg: Config) -> list[dict]:
    """Net PnL of the headline combo, credited to every leader wallet of each signal."""
    rows = db.q(
        "SELECT p.pnl_sol, s.leaders FROM positions p JOIN signals s ON s.id=p.signal_id "
        "WHERE p.status='closed' AND p.delay_s=? AND p.strategy=?",
        (cfg.report.headline_delay, cfg.report.headline_strategy),
    )
    acc: dict[str, dict] = {}
    for r in rows:
        for w in json.loads(r["leaders"]):
            a = acc.setdefault(w, {"wallet": w, "label": cfg.label(w), "signals": 0, "pnl_sol": 0.0, "wins": 0})
            a["signals"] += 1
            a["pnl_sol"] += r["pnl_sol"]
            a["wins"] += r["pnl_sol"] > 0
    return sorted(acc.values(), key=lambda a: a["pnl_sol"], reverse=True)


def counts(db: DB) -> dict:
    return {
        "trades": db.one("SELECT COUNT(*) c FROM trades")["c"],
        "signals": db.one("SELECT COUNT(*) c FROM signals")["c"],
        "passed": db.one("SELECT COUNT(*) c FROM signals WHERE filter_passed=1")["c"],
    }


def text_report(db: DB, cfg: Config) -> str:
    c = counts(db)
    lines = [
        "Paper trading report (net SOL after all fees)",
        f"Wallet trades seen: {c['trades']} | signals: {c['signals']} | passed filters: {c['passed']}",
        "",
    ]
    cards = scorecards(db)
    if not cards:
        lines.append("No positions yet.")
    for s in cards:
        if not s.closed and not s.open:
            continue
        lines.append(
            f"{s.delay_s:>3}s {s.strategy:<9} {s.book:<14} closed {s.closed:>3}  win {s.win_rate:5.0%}  "
            f"PnL {s.pnl_sol:+.3f}  avgW {s.avg_win:+.3f} avgL {s.avg_loss:+.3f}  DD {s.max_drawdown:.3f}"
        )
    attr = wallet_attribution(db, cfg)
    if attr:
        lines += ["", f"By wallet ({cfg.report.headline_delay}s, {cfg.report.headline_strategy}):"]
        for a in attr[:10]:
            lines.append(f"  {a['label']:<16} {a['signals']:>3} signals  PnL {a['pnl_sol']:+.3f}")
    return "\n".join(lines)
