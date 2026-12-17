"""Classifies and summarizes notices.

Primary path: an LLM on Amazon Bedrock returns structured JSON.
Fallback path: keyword rules. The LLM is an *enhancement*, never a dependency: if Bedrock
is disabled, throttled, slow, or returns malformed output, the notice is still delivered.
"""

from __future__ import annotations

import json
import logging
import re

from .models import Classification, Notice

log = logging.getLogger(__name__)

CATEGORIES = ("exam", "room_change", "deadline", "cancellation", "info")

_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("cancellation", ("annullat", "sospes", "rinviat", "cancelled", "canceled", "postponed")),
    ("room_change", ("cambio aula", "variazione aula", "spostat", "nuova aula", "room change")),
    ("exam", ("appello", "esame", "prenotazion", "iscrizion", "exam")),
    ("deadline", ("scadenza", "entro il", "termine", "deadline")),
]
_URGENT = {"cancellation", "room_change"}
_DATE = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?\b")

PROMPT = """You classify university notices for students. Reply with ONLY a JSON object:
{{"category": one of {categories}, "urgent": true|false, "summary": "<one sentence, same language as the notice, max 25 words>", "dates": ["YYYY-MM-DD", ...]}}
urgent=true only if a student must act or change plans within 48 hours (cancellation, room change, closing registration).

Notice title: {title}
Notice text: {body}"""


def classify_with_rules(notice: Notice) -> Classification:
    text = f"{notice.title} {notice.body}".lower()
    category = "info"
    for cat, keywords in _RULES:
        if any(k in text for k in keywords):
            category = cat
            break
    dates = ["/".join(g for g in m.groups() if g) for m in _DATE.finditer(notice.body)][:3]
    summary = notice.title if len(notice.title) <= 160 else notice.title[:157] + "..."
    return Classification(category, category in _URGENT, summary, dates, method="rules")


def _parse_llm_json(text: str) -> Classification:
    match = re.search(r"\{.*\}", text, re.DOTALL)  # tolerate prose around the JSON
    if not match:
        raise ValueError("no JSON object in model output")
    data = json.loads(match.group(0))
    category = data.get("category")
    if category not in CATEGORIES:
        raise ValueError(f"invalid category {category!r}")
    summary = str(data.get("summary", "")).strip()
    if not summary:
        raise ValueError("empty summary")
    dates = [str(d) for d in data.get("dates", []) if isinstance(d, (str, int))][:5]
    return Classification(category, bool(data.get("urgent", False)), summary[:300], dates, method="llm")


class Classifier:
    def __init__(self, bedrock_model_id: str | None = None, bedrock_client=None, metrics=None):
        self.model_id = bedrock_model_id
        self._client = bedrock_client
        self.metrics = metrics

    def _bedrock(self):
        if self._client is None:
            import boto3
            from botocore.config import Config

            # Tight timeouts: a slow LLM must not hold up delivery of an urgent notice.
            self._client = boto3.client(
                "bedrock-runtime",
                config=Config(connect_timeout=3, read_timeout=15, retries={"max_attempts": 2, "mode": "standard"}),
            )
        return self._client

    def classify(self, notice: Notice) -> Classification:
        if not self.model_id:
            return classify_with_rules(notice)
        try:
            resp = self._bedrock().converse(
                modelId=self.model_id,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "text": PROMPT.format(
                                    categories=list(CATEGORIES), title=notice.title, body=notice.body[:4000]
                                )
                            }
                        ],
                    }
                ],
                inferenceConfig={"maxTokens": 300, "temperature": 0},
            )
            text = resp["output"]["message"]["content"][0]["text"]
            result = _parse_llm_json(text)
            self._emit("ClassifierLLMSuccess")
            return result
        except Exception as exc:  # noqa: BLE001 — any LLM failure degrades to rules
            log.warning("LLM classification failed, falling back to rules: %s", exc)
            self._emit("ClassifierFallback")
            return classify_with_rules(notice)

    def _emit(self, name: str) -> None:
        if self.metrics:
            self.metrics.emit(name)
