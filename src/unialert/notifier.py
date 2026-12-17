"""Delivery channels."""

from __future__ import annotations

import html
from typing import Protocol

import requests

from .models import Classification, Notice
from .retry import RetryableError, with_retry

_ICONS = {"exam": "📝", "room_change": "🚪", "deadline": "⏰", "cancellation": "❌", "info": "ℹ️"}


def format_message(notice: Notice, c: Classification) -> str:
    """Telegram HTML. Everything from the scraped page is escaped: it is untrusted input."""
    icon = _ICONS.get(c.category, "ℹ️")
    lines = [
        f"{'🚨 ' if c.urgent else ''}{icon} <b>{html.escape(notice.source_name)}</b>",
        html.escape(c.summary),
    ]
    if c.dates:
        lines.append("📅 " + html.escape(", ".join(c.dates)))
    if notice.link:
        lines.append(f'<a href="{html.escape(notice.link, quote=True)}">Apri avviso</a>')
    return "\n".join(lines)


class Notifier(Protocol):
    def send(self, notice: Notice, classification: Classification) -> None: ...


class ConsoleNotifier:
    """Local development: print instead of sending."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, notice: Notice, classification: Classification) -> None:
        msg = format_message(notice, classification)
        self.sent.append(msg)
        print("\n--- NOTIFICATION ---\n" + msg + "\n")


class TelegramNotifier:
    """Posts to one Telegram channel or group.

    Fan-out to subscribers is delegated to Telegram: students join the channel, and we
    send one message regardless of audience size. Simpler and cheaper than storing a
    subscriber list, at the cost of per-user filtering (see README, "Future work").
    """

    API = "https://api.telegram.org/bot{token}/sendMessage"

    def __init__(self, token: str, chat_id: str, session: requests.Session | None = None, sleep=None, timeout_s=10.0):
        self.url = self.API.format(token=token)
        self.chat_id = chat_id
        self.session = session or requests.Session()
        self.timeout_s = timeout_s
        self._sleep_kw = {"sleep": sleep} if sleep else {}

    def send(self, notice: Notice, classification: Classification) -> None:
        payload = {
            "chat_id": self.chat_id,
            "text": format_message(notice, classification),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        def attempt() -> None:
            try:
                resp = self.session.post(self.url, json=payload, timeout=self.timeout_s)
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise RetryableError(f"telegram network error: {exc}") from exc
            if resp.status_code == 429:
                retry_after = (resp.json().get("parameters") or {}).get("retry_after")
                raise RetryableError("telegram rate limited", retry_after=retry_after)
            if resp.status_code >= 500:
                raise RetryableError(f"telegram HTTP {resp.status_code}")
            if not resp.ok:
                # 400/403: bad chat id, bot removed from channel... Retrying won't help;
                # the SQS redrive to the DLQ + alarm will surface it.
                raise RuntimeError(f"telegram rejected message: HTTP {resp.status_code} {resp.text[:200]}")

        with_retry(attempt, max_attempts=3, **self._sleep_kw)
