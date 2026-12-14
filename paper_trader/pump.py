"""pump.fun bonding curve + PumpSwap pool: account layouts and exact swap math.

Layouts follow pump.fun's public IDL (github.com/pump-fun/pump-public-docs, idl/pump.json
and idl/pump_amm.json). Parsing is defensive: older accounts are shorter, so fields past
the original layout are only read when present.
"""
from __future__ import annotations

import base64
import struct
from dataclasses import dataclass
from functools import lru_cache

from solders.pubkey import Pubkey

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL_MINT = "So11111111111111111111111111111111111111112"
DEFAULT_PUBKEY = "11111111111111111111111111111111"
LAMPORTS = 1_000_000_000

CURVE_DISC = bytes([23, 183, 248, 55, 96, 216, 172, 96])
POOL_DISC = bytes([241, 154, 109, 4, 17, 177, 109, 188])

# PumpSwap Pool byte offsets (8-byte discriminator first)
POOL_BASE_MINT_OFFSET = 43
POOL_QUOTE_MINT_OFFSET = 75


@lru_cache(maxsize=4096)
def bonding_curve_pda(mint: str) -> str:
    pda, _ = Pubkey.find_program_address(
        [b"bonding-curve", bytes(Pubkey.from_string(mint))],
        Pubkey.from_string(PUMP_PROGRAM),
    )
    return str(pda)


def _pk(data: bytes, off: int) -> str:
    return str(Pubkey.from_bytes(data[off : off + 32]))


@dataclass
class Curve:
    virtual_token_reserves: int
    virtual_quote_reserves: int
    real_token_reserves: int
    real_quote_reserves: int
    token_total_supply: int
    complete: bool
    creator: str
    quote_mint: str = WSOL_MINT
    created_at_slot: int | None = None

    @property
    def sol_quoted(self) -> bool:
        return self.quote_mint in (WSOL_MINT, DEFAULT_PUBKEY)

    @property
    def price_lamports_per_raw(self) -> float:
        return self.virtual_quote_reserves / self.virtual_token_reserves if self.virtual_token_reserves else 0.0


def parse_curve(data: bytes) -> Curve:
    if len(data) < 81 or data[:8] != CURVE_DISC:
        raise ValueError("not a pump.fun bonding curve account")
    vtr, vqr, rtr, rqr, supply = struct.unpack_from("<5Q", data, 8)
    complete = data[48] != 0
    creator = _pk(data, 49)
    quote_mint = WSOL_MINT
    if len(data) >= 115:
        qm = _pk(data, 83)
        if qm != DEFAULT_PUBKEY:
            quote_mint = qm
    created_at_slot = None
    if len(data) >= 174:
        (slot,) = struct.unpack_from("<Q", data, 166)
        created_at_slot = slot or None
    return Curve(vtr, vqr, rtr, rqr, supply, complete, creator, quote_mint, created_at_slot)


@dataclass
class Pool:
    address: str
    base_mint: str
    quote_mint: str
    base_vault: str
    quote_vault: str
    virtual_quote_reserves: int = 0


def parse_pool(address: str, data: bytes) -> Pool:
    if len(data) < 211 or data[:8] != POOL_DISC:
        raise ValueError("not a PumpSwap pool account")
    vq = 0
    if len(data) >= 261:
        lo, hi = struct.unpack_from("<Qq", data, 245)
        vq = (hi << 64) | lo
    return Pool(
        address=address,
        base_mint=_pk(data, 43),
        quote_mint=_pk(data, 75),
        base_vault=_pk(data, 139),
        quote_vault=_pk(data, 171),
        virtual_quote_reserves=vq,
    )


def b64(data_field) -> bytes:
    """RPC base64 account data -> bytes."""
    if isinstance(data_field, list):
        return base64.b64decode(data_field[0])
    return base64.b64decode(data_field)


# ---------- market state + constant-product math ----------


@dataclass
class Market:
    """Reserves for a constant-product quote: base = token, quote = SOL (lamports)."""

    venue: str  # "pump_curve" | "pumpswap"
    base_reserves: int
    quote_reserves: int
    real_quote_reserves: int  # SOL actually sitting there (liquidity), lamports
    max_base_out: int  # tokens actually available to buy
    fetched_at: float = 0.0

    def buy(self, quote_in_net: int) -> int:
        if quote_in_net <= 0 or self.base_reserves <= 0:
            return 0
        out = self.base_reserves * quote_in_net // (self.quote_reserves + quote_in_net)
        return min(out, self.max_base_out)

    def sell(self, base_in: int) -> int:
        if base_in <= 0 or self.base_reserves <= 0:
            return 0
        out = self.quote_reserves * base_in // (self.base_reserves + base_in)
        return min(out, self.real_quote_reserves)

    @property
    def spot_lamports_per_raw(self) -> float:
        return self.quote_reserves / self.base_reserves if self.base_reserves else 0.0


def market_from_curve(c: Curve, now: float = 0.0) -> Market:
    return Market(
        venue="pump_curve",
        base_reserves=c.virtual_token_reserves,
        quote_reserves=c.virtual_quote_reserves,
        real_quote_reserves=c.real_quote_reserves,
        max_base_out=c.real_token_reserves,
        fetched_at=now,
    )


def market_from_pool(base_vault_amount: int, quote_vault_amount: int, pool: Pool, now: float = 0.0) -> Market:
    return Market(
        venue="pumpswap",
        base_reserves=base_vault_amount,
        quote_reserves=quote_vault_amount + pool.virtual_quote_reserves,
        real_quote_reserves=quote_vault_amount,
        max_base_out=base_vault_amount,
        fetched_at=now,
    )
