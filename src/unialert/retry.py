"""Retry with exponential backoff and full jitter.

Full jitter (sleep = random(0, min(cap, base * 2**attempt))) spreads retries out so that
many clients hitting a recovering server don't retry in lockstep. See the AWS Architecture
Blog post "Exponential Backoff And Jitter".
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")
log = logging.getLogger(__name__)


class RetryableError(Exception):
    """Raise for failures worth retrying (timeouts, 5xx, 429)."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def backoff_delay(attempt: int, base: float = 0.5, cap: float = 20.0, rng: random.Random | None = None) -> float:
    rng = rng or random
    return rng.uniform(0, min(cap, base * (2**attempt)))


def with_retry[T](
    fn: Callable[[], T],
    *,
    max_attempts: int = 4,
    base: float = 0.5,
    cap: float = 20.0,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> T:
    """Call fn, retrying RetryableError up to max_attempts total attempts.

    Non-retryable exceptions propagate immediately: retrying a 404 or a parse error
    only adds load to the remote server without any chance of success.
    """
    for attempt in range(max_attempts):
        try:
            return fn()
        except RetryableError as exc:
            if attempt == max_attempts - 1:
                raise
            delay = backoff_delay(attempt, base, cap, rng)
            if exc.retry_after is not None:
                delay = max(delay, min(exc.retry_after, cap))
            log.warning("retryable failure (attempt %d/%d): %s; sleeping %.2fs", attempt + 1, max_attempts, exc, delay)
            sleep(delay)
    raise AssertionError("unreachable")
