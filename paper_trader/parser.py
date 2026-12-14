"""Turn a jsonParsed Solana transaction into buy/sell trades for one wallet.

Works on balance changes, so it is DEX-agnostic: if the wallet's SOL went down and a
token went up, that's a buy (and vice versa). Venue is tagged from the programs involved.
"""
from __future__ import annotations

from dataclasses import dataclass

from .pump import PUMP_AMM_PROGRAM, PUMP_PROGRAM, WSOL_MINT


@dataclass
class Trade:
    signature: str
    slot: int
    block_time: float
    wallet: str
    mint: str
    side: str  # "buy" | "sell"
    venue: str  # "pump_curve" | "pumpswap" | "other"
    token_amount: int  # raw units, positive
    decimals: int
    sol_amount: float  # SOL spent (buy) or received (sell), excluding the network fee


def _keys(tx: dict) -> list[str]:
    msg = tx["transaction"]["message"]
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in msg.get("accountKeys", [])]
    loaded = (tx.get("meta") or {}).get("loadedAddresses") or {}
    # jsonParsed usually already includes loaded addresses in accountKeys; only append if missing
    extra = [a for a in (loaded.get("writable", []) + loaded.get("readonly", [])) if a not in keys]
    return keys + extra


def _token_deltas(meta: dict, owner: str) -> dict[str, tuple[int, int]]:
    """mint -> (raw delta, decimals) for token accounts owned by `owner`."""
    out: dict[str, list[int]] = {}

    def add(entries, sign):
        for b in entries or []:
            if b.get("owner") != owner:
                continue
            amt = int(b["uiTokenAmount"]["amount"])
            d = out.setdefault(b["mint"], [0, int(b["uiTokenAmount"].get("decimals", 0))])
            d[0] += sign * amt

    add(meta.get("preTokenBalances"), -1)
    add(meta.get("postTokenBalances"), +1)
    return {m: (v[0], v[1]) for m, v in out.items() if v[0] != 0}


def venue_of(tx: dict) -> str:
    keys = set(_keys(tx))
    if PUMP_PROGRAM in keys:
        return "pump_curve"
    if PUMP_AMM_PROGRAM in keys:
        return "pumpswap"
    return "other"


def parse_trades(tx: dict | None, wallet: str, signature: str | None = None) -> list[Trade]:
    if not tx:
        return []
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []
    keys = _keys(tx)
    if wallet not in keys:
        return []
    idx = keys.index(wallet)
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    if idx >= len(pre) or idx >= len(post):
        return []
    lamports = post[idx] - pre[idx]
    if idx == 0:  # fee payer: don't count the network fee as trade size
        lamports += int(meta.get("fee") or 0)

    deltas = _token_deltas(meta, wallet)
    wsol = deltas.pop(WSOL_MINT, (0, 9))[0]
    sol_delta = (lamports + wsol) / 1e9

    # Only clean SOL <-> one token swaps. Token-to-token routes and transfers are skipped.
    if len(deltas) != 1:
        return []
    (mint, (tok, dec)), = deltas.items()
    if tok > 0 and sol_delta < 0:
        side = "buy"
    elif tok < 0 and sol_delta > 0:
        side = "sell"
    else:
        return []

    sig = signature or tx["transaction"]["signatures"][0]
    return [
        Trade(
            signature=sig,
            slot=int(tx.get("slot") or 0),
            block_time=float(tx.get("blockTime") or 0),
            wallet=wallet,
            mint=mint,
            side=side,
            venue=venue_of(tx),
            token_amount=abs(tok),
            decimals=dec,
            sol_amount=abs(sol_delta),
        )
    ]


def token_gainers(tx: dict, mint: str) -> dict[str, int]:
    """owner -> raw token increase of `mint` in this tx (used for bundle detection)."""
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return {}
    acc: dict[str, int] = {}
    for sign, entries in ((-1, meta.get("preTokenBalances")), (1, meta.get("postTokenBalances"))):
        for b in entries or []:
            if b.get("mint") != mint or not b.get("owner"):
                continue
            acc[b["owner"]] = acc.get(b["owner"], 0) + sign * int(b["uiTokenAmount"]["amount"])
    return {o: d for o, d in acc.items() if d > 0}
