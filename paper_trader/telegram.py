"""Telegram alerts via the Bot API. Failures are logged, never fatal."""
from __future__ import annotations

import html
import logging

import httpx

from .config import TelegramCfg

log = logging.getLogger(__name__)


class Telegram:
    def __init__(self, cfg: TelegramCfg, client: httpx.AsyncClient | None = None):
        self.cfg = cfg
        self.client = client or httpx.AsyncClient(timeout=15)
        self.sent: list[str] = []  # handy for tests / dry runs

    async def send(self, text: str, pre: bool = False) -> None:
        self.sent.append(text)
        if not self.cfg.enabled:
            log.info("[telegram disabled] %s", text.replace("\n", " | ")[:300])
            return
        body = f"<pre>{html.escape(text)}</pre>" if pre else text
        try:
            r = await self.client.post(
                f"https://api.telegram.org/bot{self.cfg.bot_token}/sendMessage",
                json={"chat_id": self.cfg.chat_id, "text": body[:4000], "parse_mode": "HTML", "disable_web_page_preview": True},
            )
            if r.status_code != 200:
                log.warning("telegram send failed: %s %s", r.status_code, r.text[:200])
        except httpx.HTTPError as e:
            log.warning("telegram send failed: %s", e)

    async def chat_ids(self) -> list[tuple[str, str]]:
        r = await self.client.get(f"https://api.telegram.org/bot{self.cfg.bot_token}/getUpdates")
        out = []
        for u in r.json().get("result", []):
            chat = (u.get("message") or u.get("channel_post") or {}).get("chat") or {}
            if chat:
                out.append((str(chat["id"]), chat.get("title") or chat.get("username") or chat.get("first_name", "")))
        return sorted(set(out))
