"""Core business logic, free of AWS glue so it can be unit-tested in milliseconds."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from .classifier import Classifier
from .fetcher import Fetcher
from .metrics import Metrics
from .models import Notice, SourceConfig
from .notifier import Notifier
from .parser import parse_notices
from .repository import (
    STATUS_BASELINE,
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_SUPPRESSED,
    Repository,
)

log = logging.getLogger(__name__)


@dataclass
class ScanResult:
    source_id: str
    ok: bool
    published: int = 0
    baseline: int = 0
    suppressed: int = 0
    not_modified: bool = False
    error: str | None = None


def scan_source(
    source: SourceConfig,
    fetcher: Fetcher,
    repo: Repository,
    publish: Callable[[Notice], None],
    metrics: Metrics,
) -> ScanResult:
    """Fetch one source and publish each notice never seen before, exactly once.

    Failure of one source never affects the others: every exception is caught here,
    counted, and turned into a metric that an alarm watches.
    """
    state = repo.get_state(source.id)
    started = time.monotonic()
    dims = {"Source": source.id}

    try:
        fetched = fetcher.fetch(source.url, state.etag, state.last_modified)
        if fetched.not_modified:
            result = ScanResult(source.id, ok=True, not_modified=True)
        else:
            notices = parse_notices(fetched.text or "", source)
            result = _process_notices(source, notices, state.bootstrapped, repo, publish, metrics)
            state.etag, state.last_modified = fetched.etag, fetched.last_modified
            state.bootstrapped = True
    except Exception as exc:  # noqa: BLE001 — isolate failures per source
        state.consecutive_failures += 1
        repo.put_state(source.id, state)
        log.exception("scan failed for %s (consecutive failures: %d)", source.id, state.consecutive_failures)
        metrics.emit("ScrapeFailure", **dims)
        metrics.emit("ConsecutiveFailures", state.consecutive_failures, **dims)
        return ScanResult(source.id, ok=False, error=f"{type(exc).__name__}: {exc}")

    state.consecutive_failures = 0
    repo.put_state(source.id, state)
    metrics.emit("ScrapeSuccess", **dims)
    metrics.emit("ScrapeLatency", (time.monotonic() - started) * 1000, unit="Milliseconds", **dims)
    metrics.emit("NewNotices", result.published, **dims)
    return result


def _process_notices(
    source: SourceConfig,
    notices: list[Notice],
    bootstrapped: bool,
    repo: Repository,
    publish: Callable[[Notice], None],
    metrics: Metrics,
) -> ScanResult:
    result = ScanResult(source.id, ok=True)

    # First scan of a new source: everything on the page is "new" to us but old to students.
    # Record it silently instead of flooding the channel with 40 stale notices.
    if not bootstrapped:
        for n in notices:
            if repo.try_insert_notice(n, STATUS_BASELINE):
                result.baseline += 1
        log.info("bootstrapped %s with %d baseline notices", source.id, result.baseline)
        return result

    fresh = [n for n in notices if not repo.exists(n.source_id, n.content_hash)]

    # Anomaly guardrail: a redesign of the page changes every hash at once.
    if len(fresh) > source.max_new_per_run:
        for n in fresh:
            if repo.try_insert_notice(n, STATUS_SUPPRESSED):
                result.suppressed += 1
        log.warning("%s: %d new notices exceed limit %d; suppressed", source.id, len(fresh), source.max_new_per_run)
        metrics.emit("AnomalySuppressed", result.suppressed, Source=source.id)
        return result

    for n in fresh:
        # The conditional insert is the idempotency gate: if a concurrent run already
        # claimed this notice, we skip it.
        if not repo.try_insert_notice(n, STATUS_PENDING):
            continue
        try:
            publish(n)
            result.published += 1
        except Exception:
            # Roll back the claim so the next scheduled run retries publication.
            repo.delete_notice(n.source_id, n.content_hash)
            raise
    return result


def deliver(
    notice: Notice,
    repo: Repository,
    classifier: Classifier,
    notifier: Notifier,
    metrics: Metrics,
) -> bool:
    """Deliver one queued notice. Returns False if skipped as an already-sent duplicate.

    SQS is at-least-once, so the same message can arrive twice. Checking the stored status
    makes redelivery after a successful send harmless. If we crash *between* sending and
    marking SENT, the retry sends again: we deliberately choose at-least-once over
    at-most-once, because a duplicate alert is better than a missed room change.
    """
    if repo.get_status(notice.source_id, notice.content_hash) == STATUS_SENT:
        metrics.emit("DuplicateSkipped")
        return False
    classification = classifier.classify(notice)
    notifier.send(notice, classification)
    repo.set_status(notice.source_id, notice.content_hash, STATUS_SENT)
    metrics.emit("NotificationSent", Category=classification.category)
    return True
