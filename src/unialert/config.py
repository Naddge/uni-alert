"""Runtime configuration: environment variables + sources.yaml."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

from .models import SourceConfig

DEFAULT_SOURCES_PATH = Path(__file__).resolve().parent.parent / "sources.yaml"


@dataclass(frozen=True)
class Settings:
    table_name: str | None
    queue_url: str | None
    telegram_token_param: str | None
    telegram_chat_id: str | None
    bedrock_model_id: str | None
    user_agent: str
    http_timeout_s: float
    max_attempts: int
    notice_ttl_days: int

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            table_name=os.environ.get("TABLE_NAME"),
            queue_url=os.environ.get("QUEUE_URL"),
            telegram_token_param=os.environ.get("TELEGRAM_TOKEN_PARAM"),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID"),
            bedrock_model_id=os.environ.get("BEDROCK_MODEL_ID") or None,
            user_agent=os.environ.get("USER_AGENT", "UniAlert/0.1 (student project; contact: set USER_AGENT env var)"),
            http_timeout_s=float(os.environ.get("HTTP_TIMEOUT_S", "10")),
            max_attempts=int(os.environ.get("HTTP_MAX_ATTEMPTS", "4")),
            notice_ttl_days=int(os.environ.get("NOTICE_TTL_DAYS", "180")),
        )


def load_sources(path: str | Path | None = None) -> list[SourceConfig]:
    path = Path(path or os.environ.get("SOURCES_PATH") or DEFAULT_SOURCES_PATH)
    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    sources = [SourceConfig(**item) for item in raw.get("sources", [])]
    ids = [s.id for s in sources]
    if len(ids) != len(set(ids)):
        raise ValueError(f"Duplicate source ids in {path}: {ids}")
    return sources
