"""Polite, resilient HTTP fetching."""

from __future__ import annotations

from dataclasses import dataclass

import requests

from .retry import RetryableError, with_retry

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


@dataclass
class FetchResult:
    status: int
    text: str | None  # None when 304 Not Modified
    etag: str | None
    last_modified: str | None

    @property
    def not_modified(self) -> bool:
        return self.status == 304


class Fetcher:
    def __init__(
        self,
        user_agent: str,
        timeout_s: float = 10.0,
        max_attempts: int = 4,
        session: requests.Session | None = None,
        sleep=None,
    ):
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.timeout_s = timeout_s
        self.max_attempts = max_attempts
        self._sleep_kw = {"sleep": sleep} if sleep else {}

    def fetch(self, url: str, etag: str | None = None, last_modified: str | None = None) -> FetchResult:
        """GET with conditional headers, so unchanged pages cost the server almost nothing."""
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        def attempt() -> FetchResult:
            try:
                resp = self.session.get(url, headers=headers, timeout=self.timeout_s)
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise RetryableError(f"network error: {exc}") from exc

            if resp.status_code in RETRYABLE_STATUS:
                raise RetryableError(f"HTTP {resp.status_code}", retry_after=_parse_retry_after(resp))
            if resp.status_code == 304:
                return FetchResult(304, None, etag, last_modified)
            resp.raise_for_status()  # 4xx (except 429): not retryable
            if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding  # many university sites mislabel UTF-8
            return FetchResult(
                resp.status_code,
                resp.text,
                resp.headers.get("ETag"),
                resp.headers.get("Last-Modified"),
            )

        return with_retry(attempt, max_attempts=self.max_attempts, **self._sleep_kw)


def _parse_retry_after(resp: requests.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if value and value.strip().isdigit():
        return float(value)
    return None
