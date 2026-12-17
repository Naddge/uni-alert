"""Persistence. Single DynamoDB table, two item types per source:

    pk = SOURCE#<id>   sk = STATE           -> ETag, failure counter, bootstrap flag
    pk = SOURCE#<id>   sk = NOTICE#<hash>   -> notice + delivery status, auto-expired via TTL

Idempotency comes from a *conditional put* (attribute_not_exists(pk)): when two scraper
invocations race on the same notice, exactly one write succeeds, so the notice is
enqueued exactly once.
"""

from __future__ import annotations

import time
from typing import Protocol

from .models import Notice, SourceState

STATUS_PENDING = "PENDING"  # enqueued, not yet delivered
STATUS_SENT = "SENT"
STATUS_BASELINE = "BASELINE"  # seen on first scan of a source: recorded, never notified
STATUS_SUPPRESSED = "SUPPRESSED"  # anomaly guardrail tripped


class Repository(Protocol):
    def get_state(self, source_id: str) -> SourceState: ...
    def put_state(self, source_id: str, state: SourceState) -> None: ...
    def try_insert_notice(self, notice: Notice, status: str) -> bool: ...
    def exists(self, source_id: str, content_hash: str) -> bool: ...
    def get_status(self, source_id: str, content_hash: str) -> str | None: ...
    def set_status(self, source_id: str, content_hash: str, status: str) -> None: ...
    def delete_notice(self, source_id: str, content_hash: str) -> None: ...


def _pk(source_id: str) -> str:
    return f"SOURCE#{source_id}"


def _sk(content_hash: str) -> str:
    return f"NOTICE#{content_hash}"


class InMemoryRepository:
    """Used for local runs and unit tests."""

    def __init__(self) -> None:
        self.states: dict[str, SourceState] = {}
        self.notices: dict[tuple[str, str], dict] = {}

    def get_state(self, source_id: str) -> SourceState:
        s = self.states.get(source_id)
        return SourceState(**vars(s)) if s else SourceState()

    def put_state(self, source_id: str, state: SourceState) -> None:
        self.states[source_id] = SourceState(**vars(state))

    def try_insert_notice(self, notice: Notice, status: str) -> bool:
        key = (notice.source_id, notice.content_hash)
        if key in self.notices:
            return False
        self.notices[key] = {**notice.to_dict(), "status": status}
        return True

    def exists(self, source_id: str, content_hash: str) -> bool:
        return (source_id, content_hash) in self.notices

    def get_status(self, source_id: str, content_hash: str) -> str | None:
        item = self.notices.get((source_id, content_hash))
        return item["status"] if item else None

    def set_status(self, source_id: str, content_hash: str, status: str) -> None:
        self.notices[(source_id, content_hash)]["status"] = status

    def delete_notice(self, source_id: str, content_hash: str) -> None:
        self.notices.pop((source_id, content_hash), None)


class DynamoRepository:
    def __init__(self, table_name: str, ttl_days: int = 180, dynamodb_resource=None):
        import boto3
        from botocore.exceptions import ClientError

        self._ClientError = ClientError
        self.table = (dynamodb_resource or boto3.resource("dynamodb")).Table(table_name)
        self.ttl_seconds = ttl_days * 86400

    def get_state(self, source_id: str) -> SourceState:
        item = self.table.get_item(Key={"pk": _pk(source_id), "sk": "STATE"}, ConsistentRead=True).get("Item")
        if not item:
            return SourceState()
        return SourceState(
            etag=item.get("etag"),
            last_modified=item.get("last_modified"),
            consecutive_failures=int(item.get("consecutive_failures", 0)),
            bootstrapped=bool(item.get("bootstrapped", False)),
        )

    def put_state(self, source_id: str, state: SourceState) -> None:
        item = {
            "pk": _pk(source_id),
            "sk": "STATE",
            "consecutive_failures": state.consecutive_failures,
            "bootstrapped": state.bootstrapped,
            "updated_at": int(time.time()),
        }
        if state.etag:
            item["etag"] = state.etag
        if state.last_modified:
            item["last_modified"] = state.last_modified
        self.table.put_item(Item=item)

    def try_insert_notice(self, notice: Notice, status: str) -> bool:
        now = int(time.time())
        item = {
            "pk": _pk(notice.source_id),
            "sk": _sk(notice.content_hash),
            "status": status,
            "title": notice.title,
            "body": notice.body,
            "source_name": notice.source_name,
            "created_at": now,
            "expires_at": now + self.ttl_seconds,
        }
        if notice.link:
            item["link"] = notice.link
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
            return True
        except self._ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def exists(self, source_id: str, content_hash: str) -> bool:
        return self.get_status(source_id, content_hash) is not None

    def get_status(self, source_id: str, content_hash: str) -> str | None:
        item = self.table.get_item(
            Key={"pk": _pk(source_id), "sk": _sk(content_hash)},
            ProjectionExpression="#s",
            ExpressionAttributeNames={"#s": "status"},
            ConsistentRead=True,
        ).get("Item")
        return item["status"] if item else None

    def set_status(self, source_id: str, content_hash: str, status: str) -> None:
        self.table.update_item(
            Key={"pk": _pk(source_id), "sk": _sk(content_hash)},
            UpdateExpression="SET #s = :s, updated_at = :t",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": status, ":t": int(time.time())},
        )

    def delete_notice(self, source_id: str, content_hash: str) -> None:
        self.table.delete_item(Key={"pk": _pk(source_id), "sk": _sk(content_hash)})
