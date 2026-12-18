# Run the multi-source MVP

This implementation runs locally. Linux service examples are provided, but no
server or scheduler has been installed by this change. Use a test DB until the
live checks below pass on your machine.

For launch evidence and the prepared Ubuntu deployment, use
[PRODUCTION_AUDIT.md](PRODUCTION_AUDIT.md) and
[PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md). The latter supersedes the earlier
deployment outline at the bottom of this page.

## Setup after pulling the update

```bash
./scripts/setup.sh
./bin/job-radar telegram-check
```

The setup script creates a fresh runtime under `~/.cache/job-radar/venv` and browser
binaries under `~/.cache/job-radar/browsers`. The launcher selects this interpreter
explicitly and works without activating a virtualenv, including when an old
`.venv` is still activated. It also keeps Python bytecode outside Documents.
The existing `.venv`, private profile, tokens, `.env`/`data/.env` and DB are preserved.
Override `JOB_RADAR_CACHE_DIR` or `JOB_RADAR_VENV` only when using a custom location.
If a previous shell exported `PLAYWRIGHT_BROWSERS_PATH` into the project folder,
unset it before setup to use the new default browser location.
The populated candidate profile is private too. Fill the local copy with your
verified facts before scoring or drafting; the public example contains no personal
identity, work history or invented skills.

Use `./bin/job-radar` in place of `.venv/bin/python -m job_radar.cli` in the older
examples below. Legacy virtualenv commands still work with a healthy environment.
To check the bot and send an explicit connection test:

```bash
./bin/job-radar telegram-check
./bin/job-radar telegram-check --test-message
```

A traceback interrupted in `importlib.get_data`, OpenAI/Pydantic, or BeautifulSoup
is an import/startup problem, not evidence of a failed Telegram request. Connection
checks no longer import AI code; daily collection prints stage progress before
network work. AI SDK/schema imports occur when scoring or drafting is requested.

## Database backend and stored configuration

SQLite remains the default. To use Postgres (Neon for the Vercel deployment),
install `pip install -e ".[postgres]"` and set `DATABASE_URL` in `.env` or the
environment (`postgres://` or `postgresql://`; keep `sslmode=require` for Neon).
`--database` on `daily`, `crew`, `application-set` and `config-*` accepts a path or
URL and overrides `DATABASE_URL`. The schema and additive migrations are applied on
connect; concurrent first connections are serialized with an advisory lock.

```bash
./bin/job-radar config-push --kind profile --file data/candidate_profile.yaml
./bin/job-radar config-push --kind searches --file data/searches.yaml
./bin/job-radar config-push --kind companies --file data/companies.yaml
./bin/job-radar config-show --kind searches
```

`config-push` validates the YAML (searches use the same rules as `daily`) and stores
it as JSON in the `app_config` table; `config-show` prints only keys, counts and the
update time. Profile, searches and companies are read from the database only when
the local file is missing, so local runs are unchanged (no file and no stored
companies means no boards). Agent auto-add follows the same rule: with SQLite, or
whenever the local file exists, `--coach-auto-add`/`--scout-auto-add` edit the
searches/companies file; with Postgres and no local file they update the stored
`searches`/`companies` config instead, so no stray file shadows the database copy.

Backups after `daily`: SQLite keeps verified `.db` copies; Postgres writes a JSON
export of every table to `outputs/daily/backups/job-radar-*.json` (last 7 kept).
Rely on the provider's point-in-time recovery for Postgres restores. On Postgres
the run lock is a lease row in `stage_leases` (owner + expiry), so `daily`, `crew`
and the Vercel stages exclude each other across machines; a second run fails with
"another job-radar pipeline run is active". A crashed CLI run frees its lease after
one hour, a crashed stage after 330 s. SQLite keeps the host-local file lock.
Connections skip schema setup while `schema_meta.schema_version` matches the code.

## Serverless operation (Vercel)

Implemented and tested with fakes only; nothing is deployed. Step-by-step
deployment (Ukrainian): [DEPLOY_VERCEL.md](DEPLOY_VERCEL.md); security review:
[PRODUCTION_AUDIT.md](PRODUCTION_AUDIT.md#security-review--vercel-production-2026-12-18).

`api/index.py` exposes the FastAPI app from `job_radar.web`; all behaviour lives
in `job_radar.stages` (one function per stage) and the existing modules. Vercel
installs `requirements.txt` (identical to the `pyproject.toml` dependencies, checked
by a test) on Python 3.12 (`.python-version`); `api/index.py` adds `src/` to
`sys.path`, so the package does not have to be installed. HTTP transport only:
Playwright is never used on Vercel. Files are written only to `/tmp/job-radar`
(`JOB_RADAR_OUTPUT_DIR`); profile, searches and companies come from `app_config`
(`config-push`).

| Endpoint | Auth | Purpose |
| --- | --- | --- |
| `GET /api/health` | none (details: Bearer `CRON_SECRET`) | 200 when healthy, 503 otherwise (uptime monitor); public body is only `status` and the names of failing checks |
| `GET\|POST /api/cron/{stage}` | `Authorization: Bearer $CRON_SECRET` | run one stage; 409 busy, 500 failed |
| `POST /api/telegram` | `X-Telegram-Bot-Api-Secret-Token` | webhook: Applied/Skip callbacks, `/status`, `/export` |
| `GET /api/status` | Bearer `CRON_SECRET` | recent stage runs, collection progress, health |
| `GET /api/export.xlsx?exp=&sig=` | HMAC link | current review workbook |

Unset `CRON_SECRET`, `TELEGRAM_WEBHOOK_SECRET` or `TELEGRAM_BOT_TOKEN` makes the
matching endpoints refuse (503). Secrets are compared in constant time. Webhook
bodies above 64 KB get 413 before parsing. Unexpected errors return
`{"error": "internal error"}` (no exception text); `/docs` and OpenAPI are off.

### Stages

| Stage | Work | Repeat in the same window |
| --- | --- | --- |
| `collect` | Gmail alerts, saved searches, ATS boards; progress per window and source in `collect_progress` | continues with sources not done; afterwards `noop` |
| `screen` | rule screening + optional AI triage (`JOB_RADAR_TRIAGE_LIMIT`) | rescreens, cached triage |
| `score` | AI scoring of eligible rows (`JOB_RADAR_SCORE_LIMIT`, default 0 = skipped) | cached scores, no new calls |
| `crew` | writer, inbox, weekly coach and scout | each agent dedupes itself |
| `digest` | one Telegram digest per window with a 7-day Excel link | outbox: never sent twice |
| `maintenance` | health alerts, opt-in weekly gzipped JSON backup to Telegram, pruning after 60 days | backup once per ISO week |

A window is the Vienna date (morning) or `<date>-pm` after 14:00 (evening). The
evening digest is only sent when it has new vacancies (`JOB_RADAR_EVENING_DIGEST`).
Every stage stops starting new work when its budget (`JOB_RADAR_BUDGET_SECONDS`,
default 240 of the 300 s limit) is nearly spent: a source starts only with 25 s
(board), 45 s (Gmail) or 60 s (search) left, paid AI calls and scout board probes
stop at the deadline without marking items failed. A failed or deferred source is
retried by the next invocation in the window, at most `JOB_RADAR_MAX_SOURCE_ATTEMPTS`
(2) times. All stages except `maintenance` share the `pipeline` lease, so
overlapping invocations return `busy`; `maintenance` has its own lease.

Run any stage locally with the same code (preview without Telegram):

```bash
job-radar stage collect --no-telegram
job-radar stage digest --database "$DATABASE_URL"
```

### Schedule (Europe/Vienna, `vercel.json`)

| Time | Stage | | Time | Stage |
| --- | --- | --- | --- | --- |
| 05:10 | maintenance | | 07:10 | crew |
| 05:30, 05:50, 06:10 | collect ×3 | | 07:30 | digest |
| 06:30 | screen | | 17:30, 17:50 | collect ×2 (evening window) |
| 06:50 | score | | 18:10 / 18:30 / 18:50 | screen / score / digest |

Entries are 20 minutes apart, so the order holds even with the 15-minute jitter of
the Hobby plan (a stage ends within 5 minutes; Hobby allows 100 static schedules per
deployment, 13 are used). On Pro the jitter defaults to 1 minute. The schedules use `path` targets: the single FastAPI function also
serves the webhook and health routes, which a private `schedule/v1beta` function
cannot. Vercel sends `Authorization: Bearer $CRON_SECRET` to path targets, and the
route rejects anything else. New static schedules start active in production only.

### Gmail, Telegram and AI on serverless

- Gmail: `job-radar gmail-token-export` prints the local token (refresh token and
  client, no access token) for `GMAIL_TOKEN_JSON`. Serverless never authorizes
  interactively; `invalid_grant` marks the Gmail source failed, sets the
  `gmail_invalid_grant` health signal (503) and sends one alert per day until a
  later Gmail run succeeds.
- Telegram: set `TELEGRAM_WEBHOOK_SECRET`, deploy, then
  `job-radar telegram-webhook-set --url https://<host>/api/telegram`
  (`allowed_updates` callback_query + message, pending updates kept) and check with
  `job-radar telegram-webhook-info`. While a webhook is set, `telegram-poll` gets
  nothing. Only the configured chat is processed; each `update_id` is handled once
  and the ledger request ID (`telegram:<callback id>`) makes redeliveries replays.
  Long ATS vacancy IDs use a hashed callback (`applyjob:#<sha256 prefix>`).
- AI: every stage wraps the provider with the `AI_DAILY_BUDGET_USD` ledger guard;
  exhaustion stops further calls that day and sends one alert.

### Health, alerts, backups and logs

`/api/health` is 503 when no `collect` succeeded for 36 h (or none yet, 36 h after
the first stage run), a stage failed or was interrupted twice in a row, a Telegram
delivery is `unknown`, or Gmail needs re-authorization. After every stage the same
conditions, plus a spent AI budget, produce Telegram alerts through the outbox at
most once per condition per Vienna day (`alert:<condition>:<day>:<chat hash>`).
Backups: Neon point-in-time recovery is the primary backup. Optionally
(`JOB_RADAR_TELEGRAM_BACKUP=true`, **off by default**) `maintenance` sends a gzipped
JSON export of every table to the owner chat once per ISO week (outbox key
`backup:<year>-W<week>:<chat hash>`; Telegram's bot upload limit is 50 MB). It
contains the whole database, including the private profile, and then lives in
Telegram's cloud; enable it only if that is acceptable. Vercel Blob upload is not
implemented. Local `job-radar backup` / `daily` JSON exports remain available. Each stage, webhook update and health failure
writes one JSON log line (stage, window, status, duration, counts, error count)
without vacancy data, chat IDs or secrets.

### Environment variables

`DATABASE_URL` (Neon), `CRON_SECRET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`,
`TELEGRAM_WEBHOOK_SECRET`, `PUBLIC_BASE_URL`, `GMAIL_TOKEN_JSON`, optional
`EXPORT_SIGNING_KEY`, `OPENAI_API_KEY`, `OPENAI_MODEL`, `OPENAI_BASE_URL`, price
variables and `AI_DAILY_BUDGET_USD`, plus the `JOB_RADAR_*` stage tunables listed
in `.env.example`.

## Paste filtered search URLs

```bash
.venv/bin/python -m job_radar.cli search-add \
  'https://www.linkedin.com/jobs/search/?keywords=python&location=Vienna%2C%20Austria&f_E=1%2C2&f_TPR=r604800' \
  --name linkedin-junior-vienna
.venv/bin/python -m job_radar.cli search-add \
  'https://www.karriere.at/jobs/python/wien' --name karriere-python-vienna
```

These commands create `data/searches.yaml`. Alternatively copy and edit
`searches.example.yaml`. Configure up to eight enabled searches. URLs are validated
against supported public HTTPS search hosts/paths; tracking and fragments are
removed, while actual filter values (including repeated parameters) are retained.
Login URLs, detail links, embedded account tokens, userinfo and custom ports are
rejected. Each site's own support for a filter still determines its effect.

Probe any one URL without DB writes:

```bash
.venv/bin/python -m job_radar.cli scrape \
  --url 'https://www.karriere.at/jobs/python/wien' \
  --pages 2 --limit 25 --details 3
```

Limits are independent: pages 1–10, daily jobs 1–500 per search, and detailed pages
0–25 per search. `scrape` retains its smaller 1–100 job limit. A source has an
additional 120-second budget checked between bounded requests. Playwright keeps
the original filters: karriere uses load-more; LinkedIn uses the public frontend's
HTML continuation route after the initial page. This is not an official search
API. HTTP can ignore pagination parameters; repeated native IDs stop the scan
and produce an explicit partial result instead of pretending coverage is complete.

Already collected records survive a later-page failure. Empty, blocked, expired
detail, rate-limited, malformed-layout and transient failures remain distinct.
No complete crawl or vacancy closure is inferred from a bounded scan.

## Company career boards (ATS watchlist)

Employers using Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee or Personio
publish their openings through official public job-board APIs, with full
descriptions (SmartRecruiters: snippets only). Probe a board first; nothing is
written to the database:

```bash
./bin/job-radar ats-verify --ats greenhouse --slug <slug>
./bin/job-radar ats-verify --ats lever --slug <slug> --instance eu --json
```

It prints the status, total postings, the number kept by the geography prefilter
(Vienna/Austria/remote/unknown), three sample titles and exits nonzero for
`failed`, `blocked` or `rate_limited`. Then copy `companies.example.yaml` to
`data/companies.yaml` and add verified boards (`name`, `ats`, `slug`, optional
`enabled`, Lever-only `instance: eu`; at most 100 enabled). `daily` reads it by
default (`--companies PATH` to override). A missing file means no boards; an
invalid file is reported as `Company configuration: ...` while saved searches and
email still run. Each board is an independent source in `report.sources`, named
`{ats}:{slug}` (for example `greenhouse:examplelabs`), and is fetched over plain
HTTP even when `--transport playwright` is used for searches. Details and failure
semantics: [SOURCES.md](SOURCES.md#company-career-boards-m2-implemented).

## Test email and direct collection together

Authorize Gmail first with the existing interactive `backfill --dry-run`. If using
the token created in the earlier test, set its path explicitly:

```bash
export JOB_RADAR_TOKEN=secrets/token-test.json
.venv/bin/python -m job_radar.cli daily \
  --searches data/searches.yaml --database data/mvp-v1-test.db \
  --pages 2 --limit 25 --details 3 --email-limit 20
```

`daily` always attempts direct searches independently of email success. `--no-email`
isolates direct collection for diagnosis. It commits each email and each source's
valid results, including partial batches. Errors return a nonzero exit code and
are included in `outputs/daily/report.json`; saved vacancies remain available.

Repeat the same command: identical native IDs create no new source rows; empty
fields cannot erase existing company/location/snippet/email provenance. Application
events and delivery history survive source updates. Counts can legitimately
increase when live sites publish new jobs or change their ranking.

Default output includes an Excel workbook, JSON, a Telegram preview and a checked
SQLite backup. Seven local backups are retained. Copy backups to separate private
storage for host-loss recovery; local backups alone do not provide it. Stop workers
before restoring a backup to the active DB, and test restore on a separate path.

Screening uses full requirements when present and re-evaluates outdated rules.
Expired duplicates do not suppress other active/unknown sources. Successful
description enrichment has a default 24-hour TTL and `enrich --refresh` support.
Transient refresh failure retains last good text and its stale timestamp/error.
Source-native deduplication is exact; cross-site grouping remains conservative
title/company/location matching and is not a guarantee of identifying every repost.

## Optional AI scoring

The new daily command makes **no paid calls by default**. Explicitly set
`--score-limit 3` to select at most three active eligible unapplied vacancies for scoring, using the existing
candidate profile and model configuration. Draft generation remains separate.
An unavailable model does not erase collected vacancies or prevent an unscored
review queue. Existing price settings must be maintained for cost estimates.
With scoring enabled, only successful apply/strong_apply or review>=50 scores
enter alerts; failures/unscored roles remain in Excel. Unknown hours are a separate
field, not a score penalty. Explicit full-time-only roles are excluded from daily
alerts. Without scoring, the digest clearly labels its rule-based shortlist.
Requests have configurable input/output/timeout/retry bounds in `.env.example`.
Failed scores can retry after 24h within the daily call budget; use
`--score-retry-failed` only for an explicit bounded retry of failed inputs.

## Optional AI triage of review vacancies

`--triage-limit N` (default 0 = off) adds a triage stage after screening and
before scoring. At most N `review` vacancies with a full fetched description are
classified (verdict, reason, confidence); `--triage-max-cost 0.05` caps the run's
estimated triage cost. Results are cached per description/profile/model/prompt;
failures keep the vacancy in `review` and retry after 24h. A medium/high-confidence
`eligible` verdict lets the vacancy be scored and alerted like a rule-eligible one;
a `rejected` verdict removes it from alerts but keeps it in Excel. Columns
`triage_verdict`, `triage_reason` and `effective_status` appear in
`vacancies.json` and `vacancies.xlsx`; `run_stage_history` gets a `triage` stage.

```bash
job-radar daily --no-email --triage-limit 5 --score-limit 3
```

## AI gateway and daily budget

`OPENAI_BASE_URL` (optional) routes requests through an OpenAI-compatible gateway
such as Vercel AI Gateway. `AI_DAILY_BUDGET_USD` (optional) is a hard limit on the
day's recorded AI spend across `daily` and `crew`; once reached, scoring, triage,
writer, coach and scout make no further provider calls that day and the report
lists the budget stop. Spend is recorded in the `ai_spend_ledger` table.

## Weekly scout for company boards

`crew` runs a weekly scout when an AI provider is configured. It proposes
Vienna/Austria employers with ATS slugs, verifies each board through the public
ATS API and reports only live boards with Austria postings. Add `--scout-auto-add`
to append them to `--companies data/companies.yaml` (≤5 per run, ≤100 total);
`--scout-now` forces a run. The scout is skipped until the ATS source module is
installed.

## Connect Telegram

Create a bot with BotFather, open its chat and send `/start`. Configure only your
own intended chat. The existing environment variables are supported:
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.

```bash
.venv/bin/python -m job_radar.cli telegram-connect
.venv/bin/python -m job_radar.cli telegram-check
```

Missing values are requested with hidden input. `telegram-connect` verifies access
and saves values in ignored `.env` with mode 0600. Existing shell variables take
precedence; clear stale shell values before configuring a different bot/chat.
Neither command sends by default. `--test-message` explicitly sends a connection
test. Daily delivery requires `daily --telegram`.

The daily digest includes source health, zero-result/partial outcomes and up to
eight review candidates. Applied/skipped history suppresses ordinary review
recommendations. Draft availability is not required. Buttons record confirmed
Applied/Skipped actions without depending on an AI score.

Run the callback worker against the **same database** in a separate terminal:

```bash
JOB_RADAR_DB=data/mvp-v1-test.db .venv/bin/python -m job_radar.cli telegram-poll
```

Delivery has a durable per-chat/per-Vienna-day identity. An acknowledged digest
is not resent on replay. A timeout/crash after starting a send is marked unknown
and not blindly retried; inspect Telegram and the outbox before manual recovery.
Exactly-once delivery across SQLite and Telegram cannot be guaranteed.
Per-chat vacancy identities also suppress previously alerted jobs on later days.
Pending backlog waits for a later day. Definitive HTTP 4xx rejections are safe to
retry after fixing their cause; ambiguous sends require inspection. Per-run JSON
reports and full counters are retained alongside SQLite run history.

## Application states and Excel

`outputs/daily/vacancies.xlsx` is a DB snapshot. Edit only `Зміни статусів`: copy
the native vacancy ID and its revision from `Вакансії`, choose a state and add an
optional note. Then import explicitly on the next daily cycle:

```bash
.venv/bin/python -m job_radar.cli daily --import-xlsx /path/to/reviewed.xlsx
```

The input is archived before the new snapshot is written. The JSON import receipt
lists accepted, replayed and rejected rows. Duplicate IDs, formulas, invalid states
and stale revisions are rejected. Reimporting the same edit creates no second
event. A local laptop file does not synchronize with a server automatically;
transfer it through a private channel before import, or use Telegram buttons.

CLI alternative for an explicit user-confirmed action:

```bash
.venv/bin/python -m job_radar.cli application-set linkedin:1234567890 applied \
  --request-id manual-confirmation-001 --database data/mvp-v1-test.db
```

Use a new request ID for a genuinely new action. A link click, generated letter or
notification never marks an application submitted. No auto-apply is implemented.

## Unattended Linux deployment

`deploy/` contains daily service, timer and callback worker examples. Provision a
persistent host separately, install the package and Chromium as the service user,
and edit paths/user/time before installing units. Proposed layout:

- App `/opt/job-radar`, user `jobradar`.
- Private environment `/etc/job-radar.env` and searches `/etc/job-radar-searches.yaml`.
- Persistent DB/output/tokens `/var/lib/job-radar/`.
- Browsers `/var/cache/job-radar/browsers` (match `PLAYWRIGHT_BROWSERS_PATH`).

Use absolute `JOB_RADAR_CREDENTIALS`, `JOB_RADAR_TOKEN` and candidate-profile paths
in the environment file. Validate Gmail refresh unattended on that host. The timer
example uses 08:00 `Europe/Vienna`, catches up missed runs and bounds the service
to 25 minutes; change this proposed time to your preference. Validate with
`systemd-analyze verify` and `systemd-analyze calendar` on the target Linux host
before enabling the timer and callback service.

External dead-man monitoring, off-host backup storage and deployment credentials
are not configured by these examples. Seven consecutive unattended days,
source-failure recovery, a restore drill and real Telegram delivery still form the
V1 acceptance gate. The macOS development machine cannot validate Linux units.
