"""SQLite storage. Single connection, used from one asyncio thread."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_sigs (
    signature TEXT PRIMARY KEY,
    wallet TEXT,
    seen_at REAL
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signature TEXT, slot INTEGER, block_time REAL, detected_at REAL,
    wallet TEXT, mint TEXT, side TEXT, venue TEXT,
    token_amount INTEGER, decimals INTEGER, sol_amount REAL,
    UNIQUE(signature, wallet, mint)
);
CREATE INDEX IF NOT EXISTS trades_mint_time ON trades(mint, block_time);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mint TEXT UNIQUE, trigger_time REAL, detected_at REAL,
    leaders TEXT,             -- JSON list of wallet addresses
    filter_passed INTEGER,    -- 1 pass, 0 fail, NULL not finished
    filter_detail TEXT        -- JSON
);
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER, mint TEXT, delay_s INTEGER, strategy TEXT,
    status TEXT,              -- pending_entry, open, pending_exit, closed, failed
    entry_due REAL, entry_time REAL, entry_venue TEXT,
    cost_sol REAL, tokens INTEGER,
    mark_value_sol REAL, peak_value_sol REAL,
    exit_reason TEXT, exit_due REAL, exit_time REAL, exit_sol REAL,
    pnl_sol REAL
);
CREATE INDEX IF NOT EXISTS positions_status ON positions(status);
CREATE TABLE IF NOT EXISTS wallet_info (
    wallet TEXT PRIMARY KEY,
    funder TEXT,
    funder_checked_at REAL
);
"""


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    def x(self, sql: str, args: tuple = ()) -> int:
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur.lastrowid

    # --- signatures ---
    def mark_seen(self, sig: str, wallet: str, now: float) -> bool:
        """True if this is the first time we see (sig)."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO seen_sigs(signature, wallet, seen_at) VALUES (?,?,?)", (sig, wallet, now)
        )
        self.conn.commit()
        return cur.rowcount == 1

    # --- signals ---
    def signal_leaders(self, row: sqlite3.Row) -> list[str]:
        return json.loads(row["leaders"])
