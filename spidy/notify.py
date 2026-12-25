"""Telegram: send one message per alert, and read commands.

Uses the raw Bot API over httpx — no Telegram library needed, nothing to pin.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

log = logging.getLogger("spidy.notify")

API = "https://api.telegram.org/bot{token}/{method}"


class Telegram:
    def __init__(self, token: str, timeout: float = 30.0):
        self.token = token
        self.timeout = timeout
        self._offset = 0

    def call(self, method: str, **params: Any) -> dict:
        try:
            r = httpx.post(API.format(token=self.token, method=method), json=params,
                           timeout=self.timeout)
        except Exception as e:  # noqa: BLE001 — network hiccup must not kill the tick
            log.warning("telegram %s unreachable: %s", method, type(e).__name__)
            return {"ok": False, "description": str(e)[:200]}
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            data = {"ok": False, "description": r.text[:300]}
        if not data.get("ok"):
            log.warning("telegram %s failed: %s", method, data.get("description"))
        return data

    def send(self, chat_id: str | int, text: str, disable_preview: bool = True) -> dict:
        return self.call("sendMessage", chat_id=str(chat_id), text=text[:4090],
                         disable_web_page_preview=disable_preview)

    def updates(self, poll_timeout: int = 25) -> list[dict]:
        data = self.call("getUpdates", offset=self._offset, timeout=poll_timeout,
                         allowed_updates=["message"])
        if not data.get("ok"):
            return []
        out = data.get("result", [])
        for u in out:
            self._offset = max(self._offset, u.get("update_id", 0) + 1)
        return out

    def send_alert(self, chat_id: str | int, headline: str, summary: str,
                   url: str | None) -> dict:
        # Telegram Markdown breaks on stray _ * ` [ — escape the lot, or no parse_mode.
        esc = lambda s: s.replace("_", "\\_").replace("*", "\\*").replace("`", "\\`").replace("[", "\\[")
        text = f"*{esc(headline)}*\n{esc(summary)}"
        if url:
            text += f"\n\n{url}"
        return self.call("sendMessage", chat_id=str(chat_id), text=text[:4090],
                         parse_mode="Markdown", disable_web_page_preview=False)
