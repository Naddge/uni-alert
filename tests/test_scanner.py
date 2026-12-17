import pytest

from conftest import BOARD, FakeFetcher
from unialert.classifier import Classifier
from unialert.models import SourceConfig
from unialert.notifier import ConsoleNotifier
from unialert.repository import STATUS_BASELINE, STATUS_PENDING, STATUS_SENT, STATUS_SUPPRESSED
from unialert.retry import RetryableError
from unialert.scanner import deliver, scan_source

NEW_ITEM = '<li><a href="/a/3">Cambio aula: lezione in Aula B2</a></li>'
BOARD_PLUS_ONE = BOARD.replace("</ul>", NEW_ITEM + "</ul>")


def run(source, repo, metrics, *pages):
    fetcher = FakeFetcher(*pages)
    published = []
    results = [scan_source(source, fetcher, repo, published.append, metrics) for _ in pages]
    return results, published, fetcher


def test_first_scan_is_silent_baseline(source, repo, metrics):
    (r,), published, _ = run(source, repo, metrics, BOARD)
    assert r.ok and r.baseline == 2 and published == []
    assert all(v["status"] == STATUS_BASELINE for v in repo.notices.values())
    assert repo.get_state("so").bootstrapped


def test_new_notice_published_exactly_once(source, repo, metrics):
    results, published, _ = run(source, repo, metrics, BOARD, BOARD_PLUS_ONE, BOARD_PLUS_ONE)
    assert [r.published for r in results] == [0, 1, 0]
    assert len(published) == 1 and "Aula B2" in published[0].title


def test_edited_notice_counts_as_new(source, repo, metrics):
    edited = BOARD.replace("prenotazioni aperte", "prenotazioni CHIUSE")
    _, published, _ = run(source, repo, metrics, BOARD, edited)
    assert len(published) == 1 and "CHIUSE" in published[0].body


def test_whitespace_only_change_is_not_new(source, repo, metrics):
    reformatted = BOARD.replace("Calendario lezioni", "Calendario    lezioni\n")
    _, published, _ = run(source, repo, metrics, BOARD, reformatted)
    assert published == []


def test_conditional_get_uses_stored_etag(source, repo, metrics):
    results, _, fetcher = run(source, repo, metrics, BOARD, None)
    assert fetcher.calls[1][1] == '"etag-1"'
    assert results[1].not_modified


def test_failure_is_isolated_and_counted(source, repo, metrics):
    results, _, _ = run(source, repo, metrics, BOARD, RetryableError("503"), RetryableError("503"), BOARD_PLUS_ONE)
    assert [r.ok for r in results] == [True, False, False, True]
    assert metrics.total("ScrapeFailure") == 2
    assert repo.get_state("so").consecutive_failures == 0  # reset after recovery
    assert results[3].published == 1  # nothing lost while the site was down


def test_broken_selector_is_reported_as_failure(source, repo, metrics):
    (r,), _, _ = run(source, repo, metrics, "<html><body>redesigned site</body></html>")
    assert not r.ok and "ParseError" in r.error


def test_anomaly_guardrail_suppresses_flood(repo, metrics):
    src = SourceConfig(id="x", name="X", url="https://u.example", item_selector="li", max_new_per_run=2)
    old = "<ul>" + "".join(f"<li>old {i}</li>" for i in range(5)) + "</ul>"
    redesigned = "<ul>" + "".join(f"<li>new layout {i}</li>" for i in range(5)) + "</ul>"
    results, published, _ = run(src, repo, metrics, old, redesigned)
    assert published == [] and results[1].suppressed == 5
    assert metrics.total("AnomalySuppressed") == 5
    assert sum(v["status"] == STATUS_SUPPRESSED for v in repo.notices.values()) == 5


def test_publish_failure_rolls_back_so_next_run_retries(source, repo, metrics):
    fetcher = FakeFetcher(BOARD, BOARD_PLUS_ONE, BOARD_PLUS_ONE)
    scan_source(source, fetcher, repo, lambda n: None, metrics)

    def broken(_):
        raise ConnectionError("SQS unavailable")

    r = scan_source(source, fetcher, repo, broken, metrics)
    assert not r.ok
    published = []
    r = scan_source(source, fetcher, repo, published.append, metrics)
    assert r.published == 1 and len(published) == 1


def test_deliver_marks_sent_and_skips_duplicates(source, repo, metrics):
    _, published, _ = run(source, repo, metrics, BOARD, BOARD_PLUS_ONE)
    notice = published[0]
    assert repo.get_status(notice.source_id, notice.content_hash) == STATUS_PENDING
    notifier = ConsoleNotifier()
    assert deliver(notice, repo, Classifier(), notifier, metrics) is True
    assert deliver(notice, repo, Classifier(), notifier, metrics) is False  # SQS redelivery
    assert len(notifier.sent) == 1
    assert repo.get_status(notice.source_id, notice.content_hash) == STATUS_SENT


def test_deliver_failure_leaves_status_pending_for_retry(source, repo, metrics):
    _, published, _ = run(source, repo, metrics, BOARD, BOARD_PLUS_ONE)

    class Down:
        def send(self, *_):
            raise RuntimeError("telegram down")

    with pytest.raises(RuntimeError):
        deliver(published[0], repo, Classifier(), Down(), metrics)
    assert repo.get_status(published[0].source_id, published[0].content_hash) == STATUS_PENDING
