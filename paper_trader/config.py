"""Config: YAML file with ${ENV_VAR} expansion, plus optional .env file."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_ENV = re.compile(r"\$\{([A-Z0-9_]+)\}")


def load_dotenv(path: str | Path = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _expand(obj):
    if isinstance(obj, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), obj)
    if isinstance(obj, list):
        return [_expand(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _expand(v) for k, v in obj.items()}
    return obj


@dataclass
class Wallet:
    address: str
    label: str = ""
    group: str | None = None  # wallets you KNOW are the same operator


@dataclass
class RpcCfg:
    http_url: str = ""
    ws_url: str = ""
    max_rps: float = 8.0
    poll_fallback_seconds: int = 120


@dataclass
class ConfluenceCfg:
    min_wallets: int = 2
    window_minutes: int = 30
    min_buy_sol: float = 0.05
    pump_only: bool = True


@dataclass
class FilterCfg:
    max_top10_pct: float = 30.0
    max_dev_pct: float = 5.0
    bundle_fail_wallets: int = 4
    bundle_fail_pct: float = 10.0
    bundle_slots: int = 2
    min_liquidity_sol: float = 5.0
    rugcheck: bool = True
    rugcheck_fail_levels: list[str] = field(default_factory=lambda: ["danger"])
    unknown_fails: bool = False
    funding_lookback_pages: int = 10


@dataclass
class PaperCfg:
    size_sol: float = 0.1
    delays_seconds: list[int] = field(default_factory=lambda: [2, 10, 30])
    curve_fee_bps: int = 125
    pool_fee_bps: int = 125
    bot_fee_bps: int = 100
    priority_fee_sol: float = 0.002
    price_poll_seconds: float = 5.0
    max_hold_minutes: int = 1440
    entry_give_up_seconds: int = 120
    take_profit_pct: float = 100.0
    stop_loss_pct: float = 40.0
    time_stop_minutes: int = 60
    strategies: list[str] = field(default_factory=lambda: ["mirror", "tp_sl", "time_stop"])


@dataclass
class TelegramCfg:
    bot_token: str = ""
    chat_id: str = ""
    alert_wallet_trades: bool = True
    daily_report_hour_utc: int = 13

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)


@dataclass
class ReportCfg:
    headline_delay: int = 10
    headline_strategy: str = "tp_sl"


@dataclass
class Config:
    wallets: list[Wallet]
    rpc: RpcCfg = field(default_factory=RpcCfg)
    confluence: ConfluenceCfg = field(default_factory=ConfluenceCfg)
    filters: FilterCfg = field(default_factory=FilterCfg)
    paper: PaperCfg = field(default_factory=PaperCfg)
    telegram: TelegramCfg = field(default_factory=TelegramCfg)
    report: ReportCfg = field(default_factory=ReportCfg)
    database: str = "data/paper.db"

    def wallet(self, address: str) -> Wallet | None:
        return next((w for w in self.wallets if w.address == address), None)

    def label(self, address: str) -> str:
        w = self.wallet(address)
        return (w.label if w and w.label else address[:4] + ".." + address[-4:])


def _section(cls, data):
    data = data or {}
    known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
    unknown = set(data) - set(known)
    if unknown:
        raise ValueError(f"unknown {cls.__name__} keys: {sorted(unknown)}")
    return cls(**known)


def load_config(path: str | Path = "config.yaml", dotenv: str | Path = ".env") -> Config:
    load_dotenv(dotenv)
    raw = _expand(yaml.safe_load(Path(path).read_text()) or {})
    wallets = [w if isinstance(w, dict) else {"address": w} for w in raw.get("wallets") or []]
    cfg = Config(
        wallets=[_section(Wallet, w) for w in wallets],
        rpc=_section(RpcCfg, raw.get("rpc")),
        confluence=_section(ConfluenceCfg, raw.get("confluence")),
        filters=_section(FilterCfg, raw.get("filters")),
        paper=_section(PaperCfg, raw.get("paper")),
        telegram=_section(TelegramCfg, raw.get("telegram")),
        report=_section(ReportCfg, raw.get("report")),
        database=raw.get("database", "data/paper.db"),
    )
    seen = set()
    for w in cfg.wallets:
        if w.address in seen:
            raise ValueError(f"duplicate wallet {w.address}")
        seen.add(w.address)
    bad = set(cfg.paper.strategies) - {"mirror", "tp_sl", "time_stop"}
    if bad:
        raise ValueError(f"unknown strategies: {bad}")
    return cfg
