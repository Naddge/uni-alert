"""Run the whole pipeline on your laptop, no AWS account needed.

    python -m unialert.local                 # one scan, notifications printed to console
    python -m unialert.local --loop 900      # scan every 15 minutes
    TELEGRAM_TOKEN=... TELEGRAM_CHAT_ID=... python -m unialert.local   # real Telegram

State is kept in memory, so the first scan of each run is a silent baseline. Use
--notify-on-first-scan to see notifications immediately when trying it out.
"""

from __future__ import annotations

import argparse
import logging
import os
import time

from .classifier import Classifier
from .config import Settings, load_sources
from .fetcher import Fetcher
from .metrics import NullMetrics
from .notifier import ConsoleNotifier, TelegramNotifier
from .repository import InMemoryRepository
from .scanner import deliver, scan_source


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sources", help="path to sources.yaml")
    ap.add_argument("--loop", type=int, metavar="SECONDS", help="repeat every N seconds")
    ap.add_argument("--notify-on-first-scan", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    s = Settings.from_env()
    sources = load_sources(args.sources)
    repo = InMemoryRepository()
    metrics = NullMetrics()
    fetcher = Fetcher(s.user_agent, s.http_timeout_s, s.max_attempts)
    classifier = Classifier(s.bedrock_model_id, metrics=metrics)
    if os.environ.get("TELEGRAM_TOKEN") and s.telegram_chat_id:
        notifier = TelegramNotifier(os.environ["TELEGRAM_TOKEN"], s.telegram_chat_id)
    else:
        notifier = ConsoleNotifier()

    if args.notify_on_first_scan:
        for src in sources:
            state = repo.get_state(src.id)
            state.bootstrapped = True
            repo.put_state(src.id, state)

    # Locally the "queue" is just a list drained after each scan.
    queue = []
    while True:
        for src in sources:
            r = scan_source(src, fetcher, repo, queue.append, metrics)
            print(
                f"[{src.id}] ok={r.ok} new={r.published} baseline={r.baseline} "
                f"suppressed={r.suppressed} not_modified={r.not_modified} error={r.error}"
            )
        while queue:
            deliver(queue.pop(0), repo, classifier, notifier, metrics)
        if not args.loop:
            break
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
