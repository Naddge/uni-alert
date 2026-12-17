"""End-to-end through both Lambda handlers, against moto's in-process DynamoDB and SQS."""

import json
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

from conftest import BOARD
from unialert import handlers
from unialert.models import Notice
from unialert.repository import STATUS_PENDING, STATUS_SENT, DynamoRepository

REGION = "eu-south-1"


@pytest.fixture
def aws(tmp_path, monkeypatch):
    with mock_aws():
        monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
        for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            monkeypatch.setenv(k, "testing")
        ddb = boto3.resource("dynamodb", region_name=REGION)
        ddb.create_table(
            TableName="t",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        queue_url = boto3.client("sqs", region_name=REGION).create_queue(QueueName="q")["QueueUrl"]
        sources = tmp_path / "sources.yaml"
        sources.write_text(
            "sources:\n  - id: so\n    name: SO\n    url: https://uni.example/so\n    item_selector: '#avvisi li'\n"
        )
        monkeypatch.setenv("TABLE_NAME", "t")
        monkeypatch.setenv("QUEUE_URL", queue_url)
        monkeypatch.setenv("SOURCES_PATH", str(sources))
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "@chan")
        for fn in (handlers._settings, handlers._repo, handlers._sqs, handlers._telegram):
            fn.cache_clear()
        yield {"queue_url": queue_url}


def test_conditional_put_is_idempotent(aws):
    repo = DynamoRepository("t")
    n = Notice("so", "SO", "t", "b", None)
    assert repo.try_insert_notice(n, STATUS_PENDING) is True
    assert repo.try_insert_notice(n, STATUS_PENDING) is False
    repo.set_status("so", n.content_hash, STATUS_SENT)
    assert repo.get_status("so", n.content_hash) == STATUS_SENT
    repo.delete_notice("so", n.content_hash)
    assert not repo.exists("so", n.content_hash)


def test_full_pipeline(aws):
    from conftest import FakeFetcher

    new_board = BOARD.replace("</ul>", "<li><a href='/a/3'>Lezione annullata il 21/01</a></li></ul>")
    sent = []

    class FakeTelegram:
        def send(self, notice, c):
            sent.append((notice.title, c.category))

    fetcher = FakeFetcher(BOARD, new_board)
    with (
        patch.object(handlers, "Fetcher", return_value=fetcher),
        patch.object(handlers, "_telegram", return_value=FakeTelegram()),
    ):
        handlers.scraper_handler({}, None)  # baseline
        out = handlers.scraper_handler({}, None)  # one new notice
        assert out["sources"][0]["published"] == 1

        sqs = boto3.client("sqs", region_name=REGION)
        msgs = sqs.receive_message(QueueUrl=aws["queue_url"], MaxNumberOfMessages=10)["Messages"]
        assert len(msgs) == 1

        records = [{"messageId": "m1", "body": msgs[0]["Body"]}, {"messageId": "m2", "body": msgs[0]["Body"]}]
        result = handlers.notifier_handler({"Records": records}, None)  # duplicate delivery in one batch
        assert result == {"batchItemFailures": []}
        assert sent == [("Lezione annullata il 21/01", "cancellation")]


def test_notifier_reports_only_failed_items(aws):
    good = Notice("so", "SO", "ok", "ok", None)
    DynamoRepository("t").try_insert_notice(good, STATUS_PENDING)

    class FakeTelegram:
        def send(self, notice, c):
            pass

    with patch.object(handlers, "_telegram", return_value=FakeTelegram()):
        result = handlers.notifier_handler(
            {
                "Records": [
                    {"messageId": "ok", "body": json.dumps(good.to_dict())},
                    {"messageId": "bad", "body": "{not json"},
                ]
            },
            None,
        )
    assert result == {"batchItemFailures": [{"itemIdentifier": "bad"}]}
