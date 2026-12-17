"""Turns HTML into Notice objects using CSS selectors from sources.yaml."""

from __future__ import annotations

from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .models import Notice, SourceConfig, normalize


class ParseError(Exception):
    """The page no longer matches the configured selectors (layout probably changed)."""


def parse_notices(html: str, source: SourceConfig) -> list[Notice]:
    soup = BeautifulSoup(html, "html.parser")
    items = soup.select(source.item_selector)
    if not items:
        # Zero items is almost always a broken selector, not an empty notice board.
        # Failing loudly surfaces it in metrics/alarms instead of silently missing notices.
        raise ParseError(f"selector {source.item_selector!r} matched nothing on {source.url}")

    notices: list[Notice] = []
    seen: set[str] = set()
    for item in items:
        body = item.get_text(" ", strip=True)
        if not body:
            continue
        title_el = item.select_one(source.title_selector) if source.title_selector else None
        title = title_el.get_text(" ", strip=True) if title_el else body[:120]

        link = None
        if source.link_selector:
            a = item if item.name == "a" else item.select_one(source.link_selector)
            if a is not None and a.get("href"):
                link = urljoin(source.url, a["href"])

        notice = Notice(source.id, source.name, title, body, link)
        if notice.content_hash not in seen:  # pages sometimes repeat the same item
            seen.add(notice.content_hash)
            notices.append(notice)
    return notices


__all__ = ["ParseError", "parse_notices", "normalize"]
