"""AWS Lambda entry points. Thin glue: all logic lives in scanner.py.

EventBridge (every 15 min) -> scraper_handler -> SQS -> notifier_handler -> Telegram
                                    |                         |
                                    +------ DynamoDB ---------+
"""

from __future__ import annotations

import functools
import json
import logging
from dataclasses import asdict

from .classifier import Classifier
from .config import Settings, load_sources
from .fetcher import Fetcher
from .metrics import Metrics
from .models import Notice
from .notifier import TelegramNotifier
from .repository import DynamoRepository
from .scanner import deliver, scan_source

logging.getLogger().setLevel(logging.INFO)
log = logging.getLogger(__name__)


# Built once per Lambda container and reused across warm invocations.
@functools.lru_cache(maxsize=1)
def _settings() -> Settings:
    return Settings.from_env()


@functools.lru_cache(maxsize=1)
def _repo() -> DynamoRepository:
    s = _settings()
    return DynamoRepository(s.table_name, ttl_days=s.notice_ttl_days)


@functools.lru_cache(maxsize=1)
def _sqs():
    import boto3

    return boto3.client("sqs")


@functools.lru_cache(maxsize=1)
def _telegram() -> TelegramNotifier:
    import boto3

    s = _settings()
    token = boto3.client("ssm").get_parameter(Name=s.telegram_token_param, WithDecryption=True)["Parameter"]["Value"]
    return TelegramNotifier(token, s.telegram_chat_id)


def scraper_handler(event, context):
    s = _settings()
    metrics = Metrics()
    fetcher = Fetcher(s.user_agent, s.http_timeout_s, s.max_attempts)

    def publish(notice: Notice) -> None:
        _sqs().send_message(QueueUrl=s.queue_url, MessageBody=json.dumps(notice.to_dict()))

    results = [scan_source(src, fetcher, _repo(), publish, metrics) for src in load_sources()]
    summary = [asdict(r) for r in results]
    log.info("scan summary: %s", json.dumps(summary))
    return {"sources": summary}


def notifier_handler(event, context):
    """SQS consumer using partial batch responses: only failed messages are retried."""
    metrics = Metrics()
    classifier = Classifier(_settings().bedrock_model_id, metrics=metrics)
    failures = []
    for record in event.get("Records", []):
        try:
            notice = Notice.from_dict(json.loads(record["body"]))
            deliver(notice, _repo(), classifier, _telegram(), metrics)
        except Exception:  # noqa: BLE001
            log.exception("delivery failed for message %s", record.get("messageId"))
            metrics.emit("DeliveryFailure")
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}
