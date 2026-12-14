"""Streamlit dashboard. Run:  streamlit run dashboard/app.py"""
import json
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from paper_trader.config import load_config  # noqa: E402
from paper_trader.db import DB  # noqa: E402
from paper_trader.reports import counts, scorecards, wallet_attribution  # noqa: E402

st.set_page_config(page_title="Wallet signal paper trader", layout="wide")
cfg = load_config("config.yaml")
db = DB(cfg.database)

st.title("Wallet signal paper trader")
st.caption("Paper only. Net SOL after platform fee, bot fee and priority fee on both sides.")

c = counts(db)
k1, k2, k3 = st.columns(3)
k1.metric("Wallet trades seen", c["trades"])
k2.metric("Confluence signals", c["signals"])
k3.metric("Passed safety filters", c["passed"])

st.subheader("Scorecard by delay and exit strategy")
cards = pd.DataFrame([
    {"delay (s)": s.delay_s, "strategy": s.strategy, "book": s.book, "closed": s.closed, "open": s.open,
     "win rate": round(s.win_rate * 100), "net PnL (SOL)": round(s.pnl_sol, 4), "avg win": round(s.avg_win, 4),
     "avg loss": round(s.avg_loss, 4), "max drawdown": round(s.max_drawdown, 4),
     "real avg delay (s)": round(s.avg_effective_delay, 1)}
    for s in scorecards(db)
])
st.dataframe(cards, width='stretch', hide_index=True)

st.subheader(f"Equity curve ({cfg.report.headline_delay}s, {cfg.report.headline_strategy})")
closed = pd.read_sql_query(
    "SELECT p.exit_time, p.pnl_sol, s.filter_passed FROM positions p JOIN signals s ON s.id=p.signal_id "
    "WHERE p.status='closed' AND p.delay_s=? AND p.strategy=? ORDER BY p.exit_time",
    db.conn, params=(cfg.report.headline_delay, cfg.report.headline_strategy),
)
if closed.empty:
    st.info("No closed positions yet.")
else:
    closed["time"] = pd.to_datetime(closed["exit_time"], unit="s")
    closed["all signals"] = closed["pnl_sol"].cumsum()
    closed["passed filters"] = closed["pnl_sol"].where(closed["filter_passed"] == 1, 0).cumsum()
    st.line_chart(closed.set_index("time")[["all signals", "passed filters"]])

st.subheader("By wallet")
st.dataframe(pd.DataFrame(wallet_attribution(db, cfg)), width='stretch', hide_index=True)

st.subheader("Signals")
sigs = db.q("SELECT * FROM signals ORDER BY id DESC LIMIT 200")
rows = []
for s in sigs:
    detail = json.loads(s["filter_detail"]) if s["filter_detail"] else {"checks": []}
    failed = [ch["name"] for ch in detail["checks"] if ch["status"] == "fail"]
    rows.append({
        "id": s["id"], "time": pd.to_datetime(s["trigger_time"], unit="s"), "mint": s["mint"],
        "leaders": ", ".join(cfg.label(w) for w in json.loads(s["leaders"])),
        "filters": {1: "pass", 0: "FAIL", None: "pending"}[s["filter_passed"]],
        "failed checks": ", ".join(failed),
    })
st.dataframe(pd.DataFrame(rows), width='stretch', hide_index=True)

st.subheader("Recent wallet trades")
st.dataframe(
    pd.read_sql_query("SELECT block_time, wallet, side, sol_amount, mint, venue FROM trades ORDER BY id DESC LIMIT 200", db.conn)
    .assign(block_time=lambda d: pd.to_datetime(d["block_time"], unit="s"), wallet=lambda d: d["wallet"].map(cfg.label)),
    width='stretch', hide_index=True,
)
