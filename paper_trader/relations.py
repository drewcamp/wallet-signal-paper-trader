"""Which tracked wallets are probably the same operator.

Two wallets are linked if you put them in the same `group` in config, if they were first
funded by the same address, or if one funded the other. Linked wallets count as ONE
vote for confluence. This catches lazy alt wallets, not careful ones.
"""
from __future__ import annotations

import logging
import time

from .config import Config
from .db import DB
from .rpc import Rpc, RpcError

log = logging.getLogger(__name__)


def _instructions(tx: dict):
    for ix in tx["transaction"]["message"].get("instructions", []):
        yield ix
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        for ix in inner.get("instructions", []):
            yield ix


def funder_from_tx(tx: dict, wallet: str) -> str | None:
    for ix in _instructions(tx):
        p = ix.get("parsed")
        if ix.get("program") == "system" and isinstance(p, dict) and p.get("type") in ("transfer", "createAccount"):
            info = p.get("info", {})
            if info.get("destination") == wallet or info.get("newAccount") == wallet:
                return info.get("source")
    return None


async def find_funder(rpc: Rpc, wallet: str, max_pages: int) -> str | None:
    before = None
    oldest = None
    for _ in range(max_pages):
        page = await rpc.get_signatures(wallet, limit=1000, before=before)
        if not page:
            break
        oldest = page[-1]["signature"]
        if len(page) < 1000:
            tx = await rpc.get_transaction(oldest)
            return funder_from_tx(tx, wallet) if tx else None
        before = oldest
    return None  # wallet too active to reach its first tx within the lookback


class Relations:
    def __init__(self, cfg: Config, db: DB):
        self.cfg, self.db = cfg, db
        self.group_of: dict[str, str] = {}
        self.rebuild()

    def rebuild(self) -> None:
        addrs = [w.address for w in self.cfg.wallets]
        parent = {a: a for a in addrs}

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[max(ra, rb)] = min(ra, rb)

        by_group: dict[str, str] = {}
        for w in self.cfg.wallets:
            if w.group:
                if w.group in by_group:
                    union(w.address, by_group[w.group])
                else:
                    by_group[w.group] = w.address
        funders = {r["wallet"]: r["funder"] for r in self.db.q("SELECT wallet, funder FROM wallet_info WHERE funder IS NOT NULL")}
        by_funder: dict[str, str] = {}
        for a in addrs:
            f = funders.get(a)
            if not f:
                continue
            if f in parent:
                union(a, f)
            if f in by_funder:
                union(a, by_funder[f])
            else:
                by_funder[f] = a
        self.group_of = {a: find(a) for a in addrs}

    def group(self, wallet: str) -> str:
        return self.group_of.get(wallet, wallet)

    def linked_sets(self) -> list[list[str]]:
        sets: dict[str, list[str]] = {}
        for a, g in self.group_of.items():
            sets.setdefault(g, []).append(a)
        return [v for v in sets.values() if len(v) > 1]

    async def refresh(self, rpc: Rpc, max_age_days: float = 7) -> None:
        now = time.time()
        for w in self.cfg.wallets:
            row = self.db.one("SELECT funder_checked_at FROM wallet_info WHERE wallet=?", (w.address,))
            if row and row["funder_checked_at"] and now - row["funder_checked_at"] < max_age_days * 86400:
                continue
            try:
                f = await find_funder(rpc, w.address, self.cfg.filters.funding_lookback_pages)
            except RpcError as e:
                log.warning("funder lookup failed for %s: %s", w.address, e)
                continue
            self.db.x(
                "INSERT INTO wallet_info(wallet, funder, funder_checked_at) VALUES (?,?,?) "
                "ON CONFLICT(wallet) DO UPDATE SET funder=excluded.funder, funder_checked_at=excluded.funder_checked_at",
                (w.address, f, now),
            )
        self.rebuild()
