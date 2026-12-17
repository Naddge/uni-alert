import pytest

from unialert.metrics import NullMetrics
from unialert.models import SourceConfig
from unialert.repository import InMemoryRepository

BOARD = """
<ul id="avvisi">
  <li><a href="/a/1">Calendario lezioni pubblicato</a></li>
  <li><a href="/a/2">Appello del 14/01/2027: prenotazioni aperte</a></li>
</ul>
"""


@pytest.fixture
def source():
    return SourceConfig(id="so", name="Sistemi Operativi", url="https://uni.example/so", item_selector="#avvisi li")


@pytest.fixture
def repo():
    return InMemoryRepository()


@pytest.fixture
def metrics():
    return NullMetrics()


class FakeFetcher:
    """Serves a scripted sequence of responses (str = 200 page, None = 304, Exception = raise)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def fetch(self, url, etag=None, last_modified=None):
        from unialert.fetcher import FetchResult

        self.calls.append((url, etag, last_modified))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        if r is None:
            return FetchResult(304, None, etag, last_modified)
        return FetchResult(200, r, f'"etag-{len(self.calls)}"', None)
