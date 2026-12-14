"""In-memory fake chain so the whole pipeline can be tested offline."""
from __future__ import annotations

import base64
import struct

from solders.keypair import Keypair
from solders.pubkey import Pubkey

from paper_trader.pump import CURVE_DISC, PUMP_PROGRAM, WSOL_MINT, bonding_curve_pda


def addr() -> str:
    return str(Keypair().pubkey())


def curve_bytes(vtr, vqr, rtr, rqr, supply=1_000_000_000_000_000, complete=False, creator=None, created_slot=0):
    creator = creator or addr()
    data = bytearray(CURVE_DISC)
    data += struct.pack("<5Q", vtr, vqr, rtr, rqr, supply)
    data += bytes([1 if complete else 0])
    data += bytes(Pubkey.from_string(creator))
    data += bytes([0, 0])  # mayhem, cashback
    data += bytes(Pubkey.from_string(WSOL_MINT))  # quote_mint
    data += bytes(166 - len(data))  # fee fields etc.
    data += struct.pack("<Q", created_slot)
    return bytes(data)


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeRpc:
    def __init__(self):
        self.accounts: dict[str, dict] = {}  # address -> account dict (base64 or jsonParsed shape)
        self.parsed: dict[str, dict] = {}
        self.txs: dict[str, dict] = {}
        self.sigs: dict[str, list[dict]] = {}
        self.supply: dict[str, int] = {}
        self.largest: dict[str, list[dict]] = {}
        self.holdings: dict[tuple[str, str], int] = {}
        self.calls = 0

    # setup helpers
    def set_curve(self, mint, **kw):
        data = curve_bytes(**kw)
        self.accounts[bonding_curve_pda(mint)] = {"data": [base64.b64encode(data).decode(), "base64"], "owner": PUMP_PROGRAM}

    def set_mint(self, mint, mint_auth=None, freeze_auth=None, supply=1_000_000_000_000_000):
        self.parsed[mint] = {"data": {"parsed": {"info": {"mintAuthority": mint_auth, "freezeAuthority": freeze_auth}}}}
        self.supply[mint] = supply

    # rpc surface
    async def get_transaction(self, sig):
        return self.txs.get(sig)

    async def get_signatures(self, address, limit=1000, before=None, until=None):
        s = self.sigs.get(address, [])
        if before:
            idx = [x["signature"] for x in s].index(before) + 1
            s = s[idx:]
        return s[:limit]

    async def get_account(self, address, encoding="base64"):
        self.calls += 1
        return (self.parsed if encoding == "jsonParsed" else self.accounts).get(address)

    async def get_accounts(self, addresses, encoding="base64"):
        self.calls += 1
        src = self.parsed if encoding == "jsonParsed" else self.accounts
        return [src.get(a) for a in addresses]

    async def get_token_supply(self, mint):
        return self.supply[mint]

    async def get_largest_token_accounts(self, mint):
        return self.largest.get(mint, [])

    async def get_owner_token_amount(self, owner, mint):
        return self.holdings.get((owner, mint), 0)

    async def get_program_accounts(self, program, filters):
        return []

    async def close(self):
        pass


def swap_tx(sig, wallet, mint, sol_delta_lamports, token_delta, slot=1, block_time=0.0, program=PUMP_PROGRAM, fee=5000, err=None):
    """A jsonParsed-shaped tx where `wallet` (fee payer) swaps SOL for `mint`."""
    pre_sol = 10 * 10**9
    post_sol = pre_sol + sol_delta_lamports - fee
    pre_tok = 1_000_000 if token_delta < 0 else 0
    return {
        "slot": slot,
        "blockTime": block_time,
        "transaction": {
            "signatures": [sig],
            "message": {"accountKeys": [{"pubkey": wallet}, {"pubkey": program}], "instructions": []},
        },
        "meta": {
            "err": err,
            "fee": fee,
            "preBalances": [pre_sol, 1],
            "postBalances": [post_sol, 1],
            "preTokenBalances": [
                {"accountIndex": 2, "mint": mint, "owner": wallet, "uiTokenAmount": {"amount": str(pre_tok), "decimals": 6}}
            ],
            "postTokenBalances": [
                {"accountIndex": 2, "mint": mint, "owner": wallet, "uiTokenAmount": {"amount": str(pre_tok + token_delta), "decimals": 6}}
            ],
        },
    }
