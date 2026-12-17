import json
import random
from unittest.mock import MagicMock

import pytest
import requests

from unialert.classifier import Classifier, classify_with_rules
from unialert.fetcher import Fetcher
from unialert.metrics import Metrics
from unialert.models import Notice, SourceConfig
from unialert.notifier import TelegramNotifier, format_message
from unialert.parser import ParseError, parse_notices
from unialert.retry import RetryableError, backoff_delay, with_retry


# ---------- retry ----------
def test_backoff_is_bounded_and_grows():
    rng = random.Random(0)
    for attempt in range(10):
        assert 0 <= backoff_delay(attempt, base=0.5, cap=20, rng=rng) <= min(20, 0.5 * 2**attempt)


def test_retry_succeeds_after_transient_failures():
    calls, sleeps = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RetryableError("503")
        return "ok"

    assert with_retry(flaky, max_attempts=4, sleep=sleeps.append) == "ok"
    assert len(calls) == 3 and len(sleeps) == 2


def test_retry_gives_up_and_honours_retry_after():
    sleeps = []
    with pytest.raises(RetryableError):
        with_retry(
            lambda: (_ for _ in ()).throw(RetryableError("429", retry_after=7)), max_attempts=3, sleep=sleeps.append
        )
    assert sleeps and all(s >= 7 for s in sleeps)


def test_non_retryable_errors_are_not_retried():
    calls = []

    def bad():
        calls.append(1)
        raise ValueError("404")

    with pytest.raises(ValueError):
        with_retry(bad, sleep=lambda s: None)
    assert len(calls) == 1


# ---------- fetcher ----------
def _resp(status, text="", headers=None):
    r = requests.Response()
    r.status_code = status
    r._content = text.encode()
    r.headers.update(headers or {})
    r.encoding = "utf-8"
    return r


def test_fetcher_retries_5xx_then_succeeds():
    session = MagicMock(spec=requests.Session)
    session.headers = {}
    session.get.side_effect = [_resp(503), requests.Timeout(), _resp(200, "<p>ok</p>", {"ETag": '"e1"'})]
    f = Fetcher("test-agent", sleep=lambda s: None, session=session)
    result = f.fetch("https://u.example")
    assert result.text == "<p>ok</p>" and result.etag == '"e1"'
    assert session.get.call_count == 3
    assert session.headers["User-Agent"] == "test-agent"


def test_fetcher_sends_conditional_headers_and_handles_304():
    session = MagicMock(spec=requests.Session)
    session.headers = {}
    session.get.return_value = _resp(304)
    result = Fetcher("ua", session=session).fetch("https://u.example", etag='"e1"', last_modified="Mon")
    assert result.not_modified
    assert session.get.call_args.kwargs["headers"] == {"If-None-Match": '"e1"', "If-Modified-Since": "Mon"}


def test_fetcher_does_not_retry_404():
    session = MagicMock(spec=requests.Session)
    session.headers = {}
    session.get.return_value = _resp(404)
    with pytest.raises(requests.HTTPError):
        Fetcher("ua", session=session, sleep=lambda s: None).fetch("https://u.example")
    assert session.get.call_count == 1


# ---------- parser ----------
def test_parser_resolves_relative_links_and_dedupes():
    src = SourceConfig(id="s", name="S", url="https://u.example/dept/", item_selector="li", title_selector="b")
    html = "<li><b>T1</b> body <a href='n/1'>x</a></li><li><b>T1</b> body <a href='n/1'>x</a></li>"
    notices = parse_notices(html, src)
    assert len(notices) == 1
    assert notices[0].title == "T1" and notices[0].link == "https://u.example/dept/n/1"


def test_parser_raises_when_selector_matches_nothing():
    src = SourceConfig(id="s", name="S", url="https://u.example", item_selector=".gone")
    with pytest.raises(ParseError):
        parse_notices("<div>hi</div>", src)


# ---------- classifier ----------
N = Notice("so", "SO", "Lezione annullata", "La lezione del 21/01 è annullata.", None)


@pytest.mark.parametrize(
    "text,category,urgent",
    [
        ("Lezione annullata per sciopero", "cancellation", True),
        ("Cambio aula: si terrà in B2", "room_change", True),
        ("Aperte le prenotazioni per l'appello", "exam", False),
        ("Consegna progetto entro il 30/01", "deadline", False),
        ("Pubblicate le slide", "info", False),
    ],
)
def test_rules_classifier(text, category, urgent):
    c = classify_with_rules(Notice("s", "S", text, text, None))
    assert (c.category, c.urgent, c.method) == (category, urgent, "rules")


def _bedrock_returning(text):
    client = MagicMock()
    client.converse.return_value = {"output": {"message": {"content": [{"text": text}]}}}
    return client


def test_llm_classifier_parses_json_even_with_surrounding_prose():
    out = 'Sure! {"category": "cancellation", "urgent": true, "summary": "Lezione del 21/01 annullata.", "dates": ["2027-01-21"]}'
    c = Classifier("model", bedrock_client=_bedrock_returning(out)).classify(N)
    assert (c.category, c.urgent, c.method, c.dates) == ("cancellation", True, "llm", ["2027-01-21"])


@pytest.mark.parametrize("bad_output", ["not json", '{"category": "party", "summary": "x"}', '{"category": "info"}'])
def test_llm_classifier_falls_back_on_bad_output(bad_output):
    c = Classifier("model", bedrock_client=_bedrock_returning(bad_output)).classify(N)
    assert c.method == "rules" and c.category == "cancellation"


def test_llm_classifier_falls_back_on_exception():
    client = MagicMock()
    client.converse.side_effect = TimeoutError("bedrock slow")
    assert Classifier("model", bedrock_client=client).classify(N).method == "rules"


# ---------- notifier ----------
def test_message_escapes_untrusted_html():
    n = Notice("s", "<script>", "t", "b", 'https://u.example/?a="x"')
    msg = format_message(n, classify_with_rules(Notice("s", "s", "<b>evil</b>", "", None)))
    assert "<script>" not in msg and "&lt;b&gt;evil" in msg and "&quot;x&quot;" in msg


def test_telegram_retries_on_429_with_retry_after():
    session = MagicMock(spec=requests.Session)
    rate_limited = _resp(429, json.dumps({"ok": False, "parameters": {"retry_after": 2}}))
    session.post.side_effect = [rate_limited, _resp(200, '{"ok": true}')]
    sleeps = []
    TelegramNotifier("tok", "@chan", session=session, sleep=sleeps.append).send(N, classify_with_rules(N))
    assert session.post.call_count == 2 and sleeps[0] >= 2
    assert session.post.call_args.kwargs["json"]["chat_id"] == "@chan"


def test_telegram_does_not_retry_on_400():
    session = MagicMock(spec=requests.Session)
    session.post.return_value = _resp(400, '{"ok": false, "description": "chat not found"}')
    with pytest.raises(RuntimeError):
        TelegramNotifier("tok", "@chan", session=session, sleep=lambda s: None).send(N, classify_with_rules(N))
    assert session.post.call_count == 1


# ---------- metrics ----------
def test_emf_format(capsys):
    Metrics().emit("ScrapeSuccess", Source="so")
    record = json.loads(capsys.readouterr().out)
    meta = record["_aws"]["CloudWatchMetrics"][0]
    assert meta["Namespace"] == "UniAlert" and meta["Dimensions"] == [["Source"], []]
    assert record["ScrapeSuccess"] == 1 and record["Source"] == "so"
