"""End-to-end on a fake chain: wallet buys -> signal -> filters -> paper fills -> exits -> report."""
import asyncio
import json

import pytest

from paper_trader.app import App
from paper_trader.config import Config, PaperCfg, Wallet
from paper_trader.parser import Trade
from paper_trader.pump import bonding_curve_pda
from paper_trader.reports import scorecards, text_report
from paper_trader.telegram import Telegram
from paper_trader.config import TelegramCfg

from .fakes import Clock, FakeRpc, addr, swap_tx

V_TOK, V_SOL, R_TOK = 1_073_000_000_000_000, 30_000_000_000, 793_100_000_000_000
SUPPLY = 1_000_000_000_000_000


def build(rug_risks=None, holder_pct=8.0):
    rpc, clock = FakeRpc(), Clock()
    a, b, c, mint, creator, bundler, holder = (addr() for _ in range(7))
    pda = bonding_curve_pda(mint)
    # coin already pumped a bit: 40 SOL in the curve
    bought = V_TOK * 40 * 10**9 // (V_SOL + 40 * 10**9)
    rpc.set_curve(mint, vtr=V_TOK - bought, vqr=V_SOL + 40 * 10**9, rtr=R_TOK - bought, rqr=40 * 10**9,
                  creator=creator, created_slot=100)
    rpc.set_mint(mint, supply=SUPPLY)
    ta_curve, ta_holder = addr(), addr()
    rpc.largest[mint] = [{"address": ta_curve, "amount": str(R_TOK - bought)},
                         {"address": ta_holder, "amount": str(int(SUPPLY * holder_pct / 100))}]
    rpc.parsed[ta_curve] = {"data": {"parsed": {"info": {"owner": pda}}}}
    rpc.parsed[ta_holder] = {"data": {"parsed": {"info": {"owner": holder}}}}
    rpc.sigs[pda] = [{"signature": "late", "slot": 500}, {"signature": "bundle", "slot": 101}, {"signature": "create", "slot": 100}]
    rpc.txs["create"] = swap_tx("create", creator, mint, -10**9, 10**12, slot=100)
    rpc.txs["bundle"] = swap_tx("bundle", bundler, mint, -10**9, 10**12, slot=101)
    rpc.holdings[(bundler, mint)] = 10**12

    async def fake_rug(m):
        return {"score_normalised": 3, "risks": rug_risks or []}

    cfg = Config(wallets=[Wallet(a, "Alpha"), Wallet(b, "Bravo"), Wallet(c, "Charlie")], database=":memory:",
                 paper=PaperCfg(delays_seconds=[2, 10], price_poll_seconds=5))
    app = App(cfg, rpc=rpc, telegram=Telegram(TelegramCfg()), clock=clock, rugcheck_fn=fake_rug)
    return app, rpc, clock, (a, b, c, mint, creator)


def T(wallet, mint, t, side="buy", sol=0.5):
    return Trade(f"{wallet[:5]}-{side}-{t}", 1, t, wallet, mint, side, "pump_curve", 10**9, 6, sol)


async def settle(app):
    await asyncio.gather(*list(app._tasks))


def set_price(rpc, mint, creator, sol_in_curve):
    bought = V_TOK * sol_in_curve * 10**9 // (V_SOL + sol_in_curve * 10**9)
    rpc.set_curve(mint, vtr=V_TOK - bought, vqr=V_SOL + sol_in_curve * 10**9, rtr=R_TOK - bought,
                  rqr=sol_in_curve * 10**9, creator=creator, created_slot=100)


@pytest.mark.asyncio
async def test_full_pipeline():
    app, rpc, clock, (a, b, c, mint, creator) = build()
    t0 = clock.t
    await app.on_trade(T(a, mint, t0), t0 + 1)
    assert app.db.one("SELECT COUNT(*) n FROM signals")["n"] == 0
    await app.on_trade(T(b, mint, t0 + 5), t0 + 6)
    await settle(app)
    sig = app.db.one("SELECT * FROM signals")
    assert sig and sig["filter_passed"] == 1, sig["filter_detail"]
    detail = json.loads(sig["filter_detail"])
    names = {ch["name"]: ch for ch in detail["checks"]}
    assert names["Top 10 holders"]["value"] == "8.0%"  # curve's tokens excluded
    assert names["Bundled buys"]["value"].startswith("1 wallets")
    assert names["Liquidity"]["value"] == "40.0 SOL"
    assert app.db.one("SELECT COUNT(*) n FROM positions")["n"] == 6  # 2 delays x 3 strategies

    clock.t = t0 + 5 + 2
    await app.engine.tick()
    assert app.db.one("SELECT COUNT(*) n FROM positions WHERE status='open'")["n"] == 3
    clock.t = t0 + 5 + 10
    await app.engine.tick()
    assert app.db.one("SELECT COUNT(*) n FROM positions WHERE status='open'")["n"] == 6

    # price runs: 40 -> 85 SOL in the curve => tp_sl positions take profit
    set_price(rpc, mint, creator, 85)
    clock.t += 6
    await app.engine.tick()
    assert app.db.one("SELECT COUNT(*) n FROM positions WHERE status='pending_exit'")["n"] == 2
    clock.t += 11
    await app.engine.tick()
    tp = app.db.q("SELECT * FROM positions WHERE strategy='tp_sl'")
    assert all(p["status"] == "closed" and p["exit_reason"] == "take_profit" and p["pnl_sol"] > 0.08 for p in tp)

    # Alpha dumps => mirror positions exit after their delay, into a lower price
    set_price(rpc, mint, creator, 50)
    sell_t = clock.t
    await app.on_trade(T(a, mint, sell_t, side="sell"), sell_t + 1)
    clock.t = sell_t + 10
    await app.engine.tick()
    mirror = app.db.q("SELECT * FROM positions WHERE strategy='mirror'")
    assert all(p["status"] == "closed" and p["exit_reason"] == "leader_sold" for p in mirror)

    # 60-minute time stop, coin bled out to 20 SOL
    set_price(rpc, mint, creator, 20)
    clock.t = t0 + 3600 + 30
    await app.engine.tick()
    clock.t += 11
    await app.engine.tick()
    ts = app.db.q("SELECT * FROM positions WHERE strategy='time_stop'")
    assert all(p["status"] == "closed" and p["pnl_sol"] < 0 for p in ts)

    cards = {(s.delay_s, s.strategy, s.book): s for s in scorecards(app.db)}
    assert cards[(2, "tp_sl", "passed filters")].wins == 1
    rep = text_report(app.db, app.cfg)
    print(rep)
    assert "tp_sl" in rep and "By wallet" in rep and "Alpha" in rep and "Charlie" not in rep
    assert any("SIGNAL #1" in m for m in app.tg.sent)


@pytest.mark.asyncio
async def test_filters_fail_on_rug_and_whales():
    app, rpc, clock, (a, b, c, mint, creator) = build(rug_risks=[{"name": "Freeze authority", "level": "danger"}], holder_pct=45)
    rpc.set_mint(mint, freeze_auth=addr(), supply=SUPPLY)
    res = await app.filters.run(mint)
    st = {ch.name: ch.status for ch in res.checks}
    assert not res.passed
    assert st["Freeze authority"] == "fail" and st["Top 10 holders"] == "fail" and st["RugCheck"] == "fail"


@pytest.mark.asyncio
async def test_entry_gives_up_without_market():
    app, rpc, clock, (a, b, c, mint, creator) = build()
    other = addr()  # no curve, no pool
    sid = app.db.x("INSERT INTO signals(mint, trigger_time, detected_at, leaders) VALUES (?,?,?,?)",
                   (other, clock.t, clock.t, json.dumps([a, b])))
    app.engine.open_signal(sid, other, clock.t)
    clock.t += 200
    await app.engine.tick()
    assert app.db.one("SELECT COUNT(*) n FROM positions WHERE signal_id=? AND status='failed'", (sid,))["n"] == 6


@pytest.mark.asyncio
async def test_watcher_processes_new_signatures_once():
    app, rpc, clock, (a, b, c, mint, creator) = build()
    rpc.sigs[a] = [{"signature": "old", "err": None}]
    await app.watcher.baseline()
    rpc.txs["new"] = swap_tx("new", a, mint, -300_000_000, 10**9, block_time=clock.t)
    rpc.sigs[a] = [{"signature": "new", "err": None}, {"signature": "old", "err": None}]
    rpc.txs["old"] = swap_tx("old", a, mint, -300_000_000, 10**9, block_time=clock.t - 999)
    await app.watcher.poll_once()
    assert app.watcher.queue.qsize() == 1
    sig, w, det = app.watcher.queue.get_nowait()
    await app.watcher.process(sig, w, det)
    await app.watcher.poll_once()  # already seen: nothing queued
    app.watcher._inflight.clear()
    assert app.watcher.queue.qsize() == 0
    row = app.db.one("SELECT * FROM trades")
    assert row["signature"] == "new" and row["side"] == "buy" and row["sol_amount"] == pytest.approx(0.3)
