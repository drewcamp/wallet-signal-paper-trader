import pytest

from paper_trader.config import Config, ConfluenceCfg, PaperCfg, Wallet
from paper_trader.confluence import Confluence
from paper_trader.db import DB
from paper_trader.engine import Costs
from paper_trader.parser import Trade, parse_trades
from paper_trader.pump import b64, bonding_curve_pda, market_from_curve, parse_curve
from paper_trader.relations import Relations

from .fakes import addr, curve_bytes, swap_tx

V_TOK, V_SOL = 1_073_000_000_000_000, 30_000_000_000  # pump.fun launch reserves


def test_curve_parse_and_math():
    creator = addr()
    c = parse_curve(curve_bytes(V_TOK, V_SOL, 793_100_000_000_000, 0, creator=creator, created_slot=123))
    assert c.creator == creator and not c.complete and c.sol_quoted and c.created_at_slot == 123
    m = market_from_curve(c)
    tokens = m.buy(1_000_000_000)  # 1 SOL in
    assert tokens == V_TOK * 10**9 // (V_SOL + 10**9)  # ~34.6M tokens
    # selling into the post-buy curve returns ~1 SOL (constant product)
    after = market_from_curve(parse_curve(curve_bytes(V_TOK - tokens, V_SOL + 10**9, 793_100_000_000_000 - tokens, 10**9)))
    assert abs(after.sell(tokens) - 10**9) < 10


def test_curve_rejects_garbage():
    with pytest.raises(ValueError):
        parse_curve(b"\x00" * 200)


def test_pda_is_stable():
    m = addr()
    assert bonding_curve_pda(m) == bonding_curve_pda(m)


def test_round_trip_costs():
    cfg = PaperCfg(size_sol=0.1, curve_fee_bps=125, bot_fee_bps=100, priority_fee_sol=0.002)
    costs = Costs(cfg)
    m = market_from_curve(parse_curve(curve_bytes(V_TOK, V_SOL, 793_100_000_000_000, 50 * 10**9)))
    buy = costs.buy(m, 0.1)
    assert buy.sol == pytest.approx(0.102)
    sell = costs.sell(m, buy.tokens)  # sell immediately into the same reserves
    loss = buy.sol - sell.sol
    # 2.25% each side + 2 x 0.002 SOL priority, plus price impact: about 0.0085 SOL on 0.1 SOL
    assert 0.0084 < loss < 0.0095


def test_parser_buy_sell_and_skips():
    w, mint = addr(), addr()
    buy = parse_trades(swap_tx("s1", w, mint, -500_000_000, 5_000_000, block_time=10), w)
    assert len(buy) == 1 and buy[0].side == "buy" and buy[0].venue == "pump_curve"
    assert buy[0].sol_amount == pytest.approx(0.5)  # network fee excluded
    sell = parse_trades(swap_tx("s2", w, mint, 700_000_000, -400_000), w)
    assert sell[0].side == "sell" and sell[0].sol_amount == pytest.approx(0.7)
    assert parse_trades(swap_tx("s3", w, mint, -1, 5, err={"x": 1}), w) == []  # failed tx
    assert parse_trades(swap_tx("s4", w, mint, 0, 5), w) == []  # airdrop, not a buy
    assert parse_trades(swap_tx("s5", w, mint, -10, 5), addr()) == []  # other wallet
    assert parse_trades(None, w) == []


def _trade(wallet, mint, t, sol=0.5, side="buy"):
    return Trade("sig" + wallet[:6] + str(t), 1, t, wallet, mint, side, "pump_curve", 1000, 6, sol)


def _store(db, tr):
    db.x("INSERT INTO trades(signature, slot, block_time, detected_at, wallet, mint, side, venue, token_amount, decimals, sol_amount) "
         "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
         (tr.signature, tr.slot, tr.block_time, tr.block_time, tr.wallet, tr.mint, tr.side, tr.venue, tr.token_amount, tr.decimals, tr.sol_amount))


def test_confluence_counts_groups_not_wallets():
    a, b, c, mint = addr(), addr(), addr(), addr()
    cfg = Config(wallets=[Wallet(a, "A", group="crew"), Wallet(b, "B", group="crew"), Wallet(c, "C")])
    db = DB(":memory:")
    conf = Confluence(ConfluenceCfg(min_wallets=2, window_minutes=30), db, Relations(cfg, db))
    t1, t2 = _trade(a, mint, 1000), _trade(b, mint, 1100)
    _store(db, t1)
    assert conf.on_buy(t1, 1000) is None
    _store(db, t2)
    assert conf.on_buy(t2, 1100) is None  # same crew: still one vote
    t3 = _trade(c, mint, 1200)
    _store(db, t3)
    sid = conf.on_buy(t3, 1200)
    assert sid is not None
    assert conf.on_buy(_trade(c, mint, 1300), 1300) is None  # one signal per coin


def test_confluence_window_and_dust():
    a, b, mint = addr(), addr(), addr()
    cfg = Config(wallets=[Wallet(a), Wallet(b)])
    db = DB(":memory:")
    conf = Confluence(ConfluenceCfg(min_wallets=2, window_minutes=30, min_buy_sol=0.05), db, Relations(cfg, db))
    old = _trade(a, mint, 0)
    _store(db, old)
    late = _trade(b, mint, 31 * 60)
    _store(db, late)
    assert conf.on_buy(late, late.block_time) is None  # outside the window
    dust_mint = addr()
    _store(db, _trade(a, dust_mint, 10, sol=0.01))
    t = _trade(b, dust_mint, 20)
    _store(db, t)
    assert conf.on_buy(t, 20) is None  # A's dust buy doesn't count


def test_relations_shared_funder():
    a, b, c, funder = addr(), addr(), addr(), addr()
    cfg = Config(wallets=[Wallet(a), Wallet(b), Wallet(c)])
    db = DB(":memory:")
    for w, f in ((a, funder), (b, funder), (c, a)):
        db.x("INSERT INTO wallet_info(wallet, funder, funder_checked_at) VALUES (?,?,1)", (w, f))
    rel = Relations(cfg, db)
    assert rel.group(a) == rel.group(b) == rel.group(c)  # b shares a's funder, c was funded by a
