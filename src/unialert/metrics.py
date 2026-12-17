"""CloudWatch metrics via Embedded Metric Format (EMF).

Lambda ships stdout to CloudWatch Logs; log lines in EMF JSON are turned into metrics
automatically. No PutMetricData calls, no extra latency, no extra IAM permissions.
"""

from __future__ import annotations

import json
import sys
import time
from typing import TextIO

NAMESPACE = "UniAlert"


class Metrics:
    def __init__(self, stream: TextIO | None = None, namespace: str = NAMESPACE):
        self.stream = stream or sys.stdout
        self.namespace = namespace

    def emit(self, name: str, value: float = 1, unit: str = "Count", **dimensions: str) -> None:
        record = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": self.namespace,
                        # Publish both per-dimension and an aggregate (no dimensions) series,
                        # so one alarm can watch "all sources" without metric math.
                        "Dimensions": [sorted(dimensions), []] if dimensions else [[]],
                        "Metrics": [{"Name": name, "Unit": unit}],
                    }
                ],
            },
            name: value,
            **dimensions,
        }
        print(json.dumps(record), file=self.stream, flush=True)


class NullMetrics(Metrics):
    def __init__(self) -> None:
        super().__init__()
        self.recorded: list[tuple[str, float, dict]] = []

    def emit(self, name: str, value: float = 1, unit: str = "Count", **dimensions: str) -> None:
        self.recorded.append((name, value, dimensions))

    def total(self, name: str) -> float:
        return sum(v for n, v, _ in self.recorded if n == name)
