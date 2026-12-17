"""Domain models."""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Any

_WS = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Collapse whitespace and lowercase, so cosmetic HTML changes don't create 'new' notices."""
    return _WS.sub(" ", text).strip().lower()


@dataclass(frozen=True)
class SourceConfig:
    """One page to monitor, described declaratively in sources.yaml."""

    id: str
    name: str
    url: str
    item_selector: str
    title_selector: str | None = None
    link_selector: str | None = "a"
    # Guardrail: if a single run finds more new items than this, the page layout probably
    # changed (every hash is "new"). We suppress notifications and raise a metric instead.
    max_new_per_run: int = 10


@dataclass(frozen=True)
class Notice:
    source_id: str
    source_name: str
    title: str
    body: str
    link: str | None

    @property
    def content_hash(self) -> str:
        """Deterministic identity of a notice: the basis of idempotency.

        If the professor edits a notice (e.g. room change), the text changes, the hash
        changes, and the edited version is treated as a new notice. That is intended.
        """
        raw = "\x1f".join([self.source_id, normalize(self.title), normalize(self.body), self.link or ""])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["content_hash"] = self.content_hash
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Notice:
        return cls(
            source_id=d["source_id"],
            source_name=d["source_name"],
            title=d["title"],
            body=d["body"],
            link=d.get("link"),
        )


@dataclass
class Classification:
    category: str  # exam | room_change | deadline | cancellation | info
    urgent: bool
    summary: str
    dates: list[str] = field(default_factory=list)
    method: str = "rules"  # "llm" or "rules": recorded for observability


@dataclass
class SourceState:
    """Per-source bookkeeping stored alongside notices."""

    etag: str | None = None
    last_modified: str | None = None
    consecutive_failures: int = 0
    bootstrapped: bool = False
