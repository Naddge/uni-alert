# UniAlert

**Get a Telegram message within 15 minutes when a professor posts a notice, a room changes, or exam registration opens.**

University notice boards are scattered across department pages, professor pages and exam portals, and nobody refreshes all of them. UniAlert polls them on a schedule, detects what's new, uses an LLM to classify and summarize it, and pushes it to a Telegram channel that students can join.

It's built as a small production service: serverless on AWS, infrastructure as code, idempotent end to end, observable, and close to free to run.

```
🚨 🚪 Sistemi Operativi (Prof. Rossi)
Cambio aula: la lezione di giovedì 21/01 si terrà in Aula B2.
📅 21/01
Apri avviso
```

**Stack:** Python · AWS Lambda, SQS, DynamoDB, EventBridge, CloudWatch, Bedrock · AWS CDK · GitHub Actions (OIDC) · pytest + moto

**Contents:** [Quick start](#quick-start) · [Architecture](#architecture) · [Design decisions](#design-decisions-and-trade-offs) · [Failure modes](#failure-modes) · [Limitations](#limitations) · [Running it](#running-it) · [Testing](#testing) · [Project layout](#project-layout) · [Future work](#future-work)

## Quick start

No AWS account needed (requires Python 3.12+ and `make`):

```bash
make install && . .venv/bin/activate
make test   # unit, AWS integration (moto) and infrastructure tests
make demo   # local fake notice board, polled every 10s
```

Then uncomment the third `<li>` in `examples/demo_board.html` and watch the alert appear. Full instructions, including real Telegram and AWS deployment, are in [Running it](#running-it).

---

## Architecture

```mermaid
flowchart LR
    EB[EventBridge<br/>every 15 min] --> S[Scraper Lambda]
    S -- conditional GET<br/>retry + backoff --> U[(University<br/>pages)]
    S -- conditional put<br/>idempotency gate --> D[(DynamoDB)]
    S -- new notices --> Q[SQS queue]
    Q --> N[Notifier Lambda]
    N -. classify + summarize .-> B[Bedrock LLM]
    N -- status check / mark SENT --> D
    N --> T[Telegram channel]
    Q -- after 3 failures --> DLQ[Dead-letter queue]
    S & N -- EMF metrics --> CW[CloudWatch<br/>dashboard + alarms] --> SNS[SNS → email]
```

| Component | Responsibility |
|---|---|
| **Scraper** (`scanner.scan_source`) | Fetches each source, parses notices with CSS selectors, writes each unseen one to DynamoDB with a conditional put, then enqueues it. |
| **Queue** (SQS + DLQ) | Decouples scraping from delivery. A Telegram outage doesn't block scraping, and failed messages are retried and then parked in the DLQ instead of being lost. |
| **Notifier** (`scanner.deliver`) | Classifies the notice (LLM with rules fallback), sends it, marks it `SENT`. Uses partial batch responses, so only failed messages are retried. |
| **DynamoDB** | Single table: per-source state (ETag, failure counter) and notices with delivery status, expired automatically after 180 days via TTL. |

## Design decisions and trade-offs

**Idempotency at both stages.** A notice's identity is the SHA-256 of its normalized content. The scraper claims it with `PutItem … ConditionExpression=attribute_not_exists(pk)`, so even if two scraper runs overlap, only one enqueues it. The notifier checks for `SENT` before delivering, which makes SQS's at-least-once redelivery harmless.

**At-least-once over at-most-once.** If the notifier crashes *after* Telegram accepted the message but *before* marking it `SENT`, the retry sends it again. I chose this deliberately: a duplicate alert is a minor annoyance, a missed room change is the failure the product exists to prevent. The scraper side has the mirror-image gap (crash between DB insert and enqueue leaves a `PENDING` notice that's never queued). Publish failures that raise are rolled back and retried on the next tick. The remaining crash window would be closed with a transactional outbox or a DynamoDB Streams trigger (see Future work).

**Being a good citizen to fragile servers.** University sites go down often, especially during exam registration. The fetcher:
- uses **conditional GET** (`If-None-Match` / `If-Modified-Since`), so an unchanged page costs the server a `304` and no body;
- retries only what's worth retrying (timeouts, 5xx, 429) with **exponential backoff and full jitter**, honouring `Retry-After`. It never retries a 404 or a parse error;
- identifies itself with a descriptive `User-Agent`;
- polls every 15 minutes. A failing source doesn't make the invocation fail or trigger extra retries: the next scheduled run *is* the retry.

**Failing loudly on silent breakage.** The worst failure for a scraper isn't the site being down, it's the site being *redesigned*: the selectors match nothing, and the service happily reports "no new notices" forever. Here a selector that matches zero items raises `ParseError`, which feeds the `ScrapeFailure` metric and alarm.

**Guardrails against floods.**
- *Bootstrap:* the first scan of a new source records everything as `BASELINE` without notifying, so adding a source doesn't spam 40 old notices.
- *Anomaly limit:* if one scan finds more than `max_new_per_run` new items (default 10), it's almost certainly a layout change that altered every hash. The items are stored as `SUPPRESSED` and an alarm fires instead of the channel getting flooded.

**The LLM is an enhancement, not a dependency.** Bedrock returns structured JSON (`category`, `urgent`, `summary`, `dates`). Output is validated, and on *any* failure (timeout, throttling, malformed JSON, unknown category) the notifier falls back to keyword rules and emits a `ClassifierFallback` metric. Bedrock is optional. Without a model ID, rules are used throughout.

**Untrusted input.** Everything scraped is HTML-escaped before it goes into a Telegram HTML message.

**Fan-out via Telegram channel.** One message to a channel reaches any number of students, so there's no subscriber table and no per-user rate limiting. The cost is that there's no per-user filtering (see Future work).

**Cost.** Everything is pay-per-use. Lambda (~3k invocations/month on ARM64/Graviton), SQS, and on-demand DynamoDB stay within or close to the AWS free tier at this scale. The main real cost is **CloudWatch custom metrics** (beyond the 10 free ones, each metric/dimension combination is billed monthly; check current pricing), which puts a typical setup at a few dollars a month. To cut it, drop the per-`Source` dimension and keep only the aggregate series.

## Failure modes

| What happens | How it's handled | How I'd know |
|---|---|---|
| University site down / slow | Retry with backoff; source marked failed; other sources unaffected; next tick retries | `ScrapeFailure`, `ConsecutiveFailures`, alarm at ≥3 failures/hour |
| Site redesigned, selectors broken | `ParseError` instead of silent "nothing new" | Same alarm |
| Redesign changes every item's hash | Notices stored `SUPPRESSED`, nothing sent | `AnomalySuppressed` alarm |
| Telegram down / rate limited | Retry honouring `retry_after`; then SQS redelivery | `DeliveryFailure` metric |
| Bot removed / bad chat id | Not retried in-process; message lands in DLQ after 3 receives | `DLQNotEmpty` alarm |
| Bedrock throttled / malformed output | Keyword rules fallback, notice still delivered | `ClassifierFallback` metric |
| SQS delivers a message twice | `SENT` status check skips it | `DuplicateSkipped` metric |
| Two scraper runs overlap | Conditional put: only one claims each notice | n/a (by construction) |

## Limitations

UniAlert reads **public, server-rendered HTML pages** with CSS selectors. It does not log in and does not run JavaScript, so it can't see:

- **Pages behind a login**: Google Classroom, Moodle/LMS courses, exam portals that require authentication. The fetcher would get the login page and the scan fails with `ParseError` (by design, rather than silently reporting "nothing new").
- **JavaScript-rendered pages**, where the notices are loaded by the browser after the page arrives.

For these, the right approach is an official API where one exists (see Future work), not scraping behind a login.

## Running it

### Locally (no AWS account needed)

Prerequisites: Python 3.12+ and `make`.

```bash
make install && . .venv/bin/activate
make test           # unit + integration (moto) + infrastructure tests
make demo           # serves a fake notice board on :8000 and polls it every 10s
```
While `make demo` runs, uncomment the third `<li>` in `examples/demo_board.html`, save, and watch the notification appear. To point it at real pages, edit `src/sources.yaml` (see the comments there on finding selectors) and run:

```bash
cd src && python -m unialert.local --notify-on-first-scan
TELEGRAM_TOKEN=... TELEGRAM_CHAT_ID=@yourchannel python -m unialert.local --loop 900   # real Telegram
```

> **Note:** locally, state is kept in memory. Every restart begins with a silent baseline scan, and notices published while the process is stopped are never sent. That's fine for trying it out. For real use, deploy to AWS, where state lives in DynamoDB.

### On AWS

Prerequisites: an AWS account, AWS CLI configured, Node.js 20+, Docker (bundles the Lambda package).

1. **Telegram:** create a bot with [@BotFather](https://t.me/BotFather), create a channel, and add the bot as an admin. The chat id is `@channelname` for a public channel.
2. **Store the token** (it never appears in code, env vars or CloudFormation):
   ```bash
   aws ssm put-parameter --name /unialert/telegram-token --type SecureString --value '<bot token>'
   ```
3. **Deploy:**
   ```bash
   npx aws-cdk@2 bootstrap            # once per account/region
   make deploy CHAT_ID=@yourchannel EMAIL=you@example.com
   # optional LLM classification (enable model access in the Bedrock console first):
   make deploy CHAT_ID=@yourchannel MODEL_ID=<bedrock model or inference profile id>
   ```
4. Open the **UniAlert** dashboard in CloudWatch. `make destroy` removes everything.

### CI/CD

`.github/workflows/ci.yml` runs lint, format check and the full test suite on every push and PR. On `main` it also deploys with `cdk deploy`, authenticating to AWS through **OIDC federation** (no long-lived access keys stored in GitHub). Deployment only turns on once you set the repository variables `AWS_DEPLOY_ROLE_ARN`, `AWS_REGION`, `TELEGRAM_CHAT_ID` (and optionally `BEDROCK_MODEL_ID`, `ALARM_EMAIL`).

## Testing

| Layer | What's covered |
|---|---|
| `test_scanner.py` | Core logic against in-memory fakes: exactly-once publish, bootstrap, edits vs. whitespace changes, ETag reuse, failure isolation and recovery, anomaly guardrail, publish rollback, duplicate delivery |
| `test_components.py` | Backoff bounds, retry/no-retry classification, `Retry-After`, conditional GET, 304, relative links, LLM JSON parsing and every fallback path, HTML escaping, Telegram 429/400, EMF format |
| `test_aws_integration.py` | Both Lambda handlers end to end against moto's DynamoDB + SQS, including a duplicate message in the same batch and partial batch failure |
| `test_infra.py` | Synthesized CloudFormation: on-demand table with TTL, DLQ redrive, partial batch responses, ARM64, schedule, alarms |

## Project layout

```
src/unialert/
  scanner.py      core logic: scan_source() and deliver()
  handlers.py     Lambda entry points (thin glue)
  fetcher.py      conditional GET + retry
  retry.py        exponential backoff with full jitter
  parser.py       CSS-selector based extraction
  repository.py   DynamoDB single-table access + in-memory fake
  classifier.py   Bedrock LLM classification with rules fallback
  notifier.py     Telegram delivery, message formatting
  metrics.py      CloudWatch Embedded Metric Format
  local.py        run everything locally
src/sources.yaml  what to monitor
infra/            AWS CDK stack
tests/
```

## Future work

- **Close the enqueue crash window** with DynamoDB Streams: the stream triggers enqueueing from the committed `PENDING` write, so DB and queue can't diverge.
- **Per-user subscriptions**: a Telegram bot command (`/subscribe sistemi-operativi`) backed by a subscriptions table, with per-user filtering by course and category.
- **Google Classroom source** via the official Classroom API (`courses.announcements.list`) with read-only OAuth scopes, plugged in as a new source type next to the HTML scraper. Note that some universities block third-party apps in their Google Workspace.
- **Headless browser fetcher** for JavaScript-rendered pages (e.g. a Lambda container image with Playwright), used per source only where needed.
- **Selector self-check**: store a structural fingerprint of each page and alert on drift *before* selectors break.
- **Calendar export**: turn the LLM-extracted dates into an `.ics` feed.

## Responsible use

Only monitor public pages, respect each site's terms of use and `robots.txt`, keep the interval at 15 minutes or more, and set `USER_AGENT` to something that identifies you.

## License

This project is released under the MIT License. See [LICENSE](LICENSE).
