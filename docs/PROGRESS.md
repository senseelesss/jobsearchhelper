# Implementation and verification log

Last updated 2026-12-18 (wave 3). This file records observed results separately from
the target architecture. No claim of full unattended V1 completion is made.

## Wave 3: M7 docs + security review + final sandbox acceptance — 2026-12-18

Security review of everything since `261e3ba`, recorded with severities in
[PRODUCTION_AUDIT.md](PRODUCTION_AUDIT.md#security-review--vercel-production-2026-12-18).
Fixed with regression tests (`tests/test_security.py`, `tests/test_http.py`):
redirect-based SSRF in `HttpClient` (non-public start URLs and redirects to IP
literals/localhost/internal names refused), weekly Telegram database backup made
**opt-in** (`JOB_RADAR_TELEGRAM_BACKUP=true`; Neon PITR is primary), export-link
`TypeError` → 500 on non-ASCII signatures (now 403), public `/api/health` reduced
to status + failing check names (full checks with the cron Bearer), 64 KB webhook
body cap (413), integer-only `update_id`, webhook 503 without a bot token (updates
no longer burnt), generic JSON 500 without exception text, draft prompt v2 treats
vacancy text as untrusted, fully encoded coach keywords, http(s)-only Telegram URL
buttons, `.gitignore` for `.env.*`/`*.db`. `git grep` of tracked files and
fixtures: no real e-mails, tokens, keys or chat IDs.

M7 docs: [DEPLOY_VERCEL.md](DEPLOY_VERCEL.md) (Ukrainian runbook: prerequisites,
import, Neon pooled/direct, every variable, `config-push`, `gmail-token-export`,
first run, webhook, uptime monitor, seven-day checklist, rollback, cost,
troubleshooting), README "Production on Vercel", MVP status table. Schedule/plan
decision (checked against current Vercel Schedules limits): Hobby allows 100
static schedules per deployment and always applies up to 15 min jitter; the 13
schedules stay unchanged, 20 min apart, so order holds with jitter (stages end
within 300 s; a rare overlap is `409 busy` and stages resume). Pro only tightens
jitter. `path` targets stay (one FastAPI function serves schedule, webhook and
health).

Observed in the sandbox: Ruff passed; SQLite mode **406 passed, 13 skipped**;
Postgres mode (local PostgreSQL 16) **419 passed**. A fresh Python 3.12.3 venv from
`requirements.txt` only (fastapi 0.168.3, starlette 1.11.1, psycopg 3.3.10,
pydantic 2.14.4, openai 2.54.0) imported `api/index.py` from outside the
repository with `VERCEL=1`. Local end-to-end smoke: uvicorn from that venv against
a fresh Postgres schema, `VERCEL=1`, secrets set, Telegram/Gmail/OpenAI unset,
outbound proxies removed. Results: health 503 `collect` on a fresh DB; cron
without/with wrong Bearer 401; unknown stage 404; `collect` with no sources 500
(`failed`, "No sources configured"), twice → public health 503 `stages`;
screen/score/crew/digest/maintenance 200 (score skipped, digest without
Telegram, backup disabled); `/api/status` 401/200; webhook without bot token 503;
with a fake bot token: no/wrong secret 401, foreign chat/callback, malformed,
boolean `update_id` and unsupported kinds ignored with 200, 70 KB body 413;
export: no/bad/non-ASCII/tampered signature 403, valid link 200 XLSX; `/docs` and
`/openapi.json` 404; no tracebacks in the server log; no outbound requests.

Still unverified (needs the owner's Vercel/Neon/Telegram/Google accounts): real
Vercel build and FastAPI entrypoint detection, schedule delivery and the Bearer
header on `path` targets, Hobby jitter in practice, Neon pooled endpoint, Telegram
webhook delivery and button presses, Gmail refresh from `GMAIL_TOKEN_JSON`
(including the 7-day expiry of OAuth apps left in *Testing*), real stage durations,
LinkedIn/karriere reachability from Vercel IPs, live ATS boards, triage/scout
quality and cost, alert delivery, uptime monitor, Neon PITR restore drill, and the
seven-day unattended acceptance.

## Wave 2: M5 Vercel application + M6 reliability — 2026-12-18

Implemented and tested with fakes only (no calls to job sites, Telegram, Gmail,
Vercel or AI; nothing deployed). `api/index.py` serves the FastAPI app from
`job_radar.web`: `/api/health` (200/503), `/api/cron/{collect,screen,score,crew,
digest,maintenance}` (constant-time Bearer `CRON_SECRET`, refuses when unset, 409
busy), `/api/telegram` (secret-token header, owner chat only, `update_id`
idempotency with one retry then abandon), `/api/status` and HMAC-signed 7-day
`/api/export.xlsx` links (also in the digest and via `/export`). `job_radar.stages`
splits the cycle into idempotent stages with a 240 s budget; `collect` stores
per-window, per-source progress so repeated invocations finish Gmail, searches and
up to 100 ATS boards and later calls are no-ops. Postgres runs use a lease table
(`stage_leases`) instead of the host-local file lock; connections skip DDL and
migrations while `schema_meta.schema_version` matches. Gmail reads
`GMAIL_TOKEN_JSON` (refresh only; `invalid_grant` → health signal + alert); CLI
gained `stage`, `gmail-token-export`, `telegram-webhook-set` and
`telegram-webhook-info`. M6: alerts once per condition per Vienna day through the
outbox (stage failed twice, collect stale > 36 h, Gmail invalid_grant, AI budget
spent), weekly gzipped JSON backup as a Telegram document, JSON stage logs without
PII, `AI_DAILY_BUDGET_USD` and a deadline guard on every AI stage. Found and fixed
on the way: Applied/Skip buttons rejected ATS vacancy IDs, and long ATS IDs could
exceed Telegram's 64-byte callback limit (now hashed).

Packaging: `requirements.txt` equals the `pyproject.toml` dependencies (fastapi and
psycopg became core), `.python-version` 3.12, `vercel.json` with `maxDuration` 300
and 13 Europe/Vienna path schedules spaced 20 min apart, `.vercelignore` for private
files. A fresh Python 3.12.3 venv built only from `requirements.txt` imported
`api/index.py` from outside the repository and served health/cron requests on
SQLite; CI gained a `vercel-bundle` job doing the same.

Observed: Ruff passed; SQLite mode **374 passed, 13 skipped**; Postgres mode
(local PostgreSQL 16.15) **387 passed**. Not verified: a real Vercel build and its
Python dependency resolution, schedule delivery and the Bearer header on path
targets, Neon pooled connections, Telegram webhook delivery, Gmail refresh from
the env token, real stage durations against live sources.

## Wave 1 merged: M1 Postgres + M2 ATS + M3/M4 agents — 2026-12-18

Wave 1 branches are merged on the M1 repository layer. The M3/M4 tables
(`triage_results`, `ai_spend_ledger`) moved into the shared schema, so they get the
same Postgres type/collation mapping; their methods use portable SQL only. No raw
SQL remains outside `storage.py`/`db.py`, and every run lock uses `run_lock_path`.
`daily` reads companies from the stored config when the `--companies` file is
missing (like profile and searches); `config-push --kind companies` validates with
the M2 watchlist rules. Coach/scout auto-add edit the local file with SQLite or when
the file exists, and update the stored `searches`/`companies` config on Postgres
without a local file.

Final counts after the merge (local PostgreSQL 16.15, Ruff passed):
SQLite mode **347 passed, 11 skipped** (Postgres cases of dual-backend tests);
Postgres mode (`JOB_RADAR_TEST_DATABASE_URL`, each test on its own schema)
**358 passed**, including 3 `sqlite_only` tests that stay on SQLite; the same 358
passed on an ICU `en-US` collation database. These counts supersede the per-branch
counts in the M1, M2 and M3/M4 notes below. Still unverified live: Neon (including
its pooled endpoint), real ATS boards, triage/scout quality and cost.

## M1 — Postgres + SQLite repository — 2026-12-18

`JobRepository` accepts a SQLite path (unchanged raw `sqlite3` connection) or a
`postgres://`/`postgresql://` URL (`DATABASE_URL`, psycopg 3 via the `postgres`
extra). `src/job_radar/db.py` holds the only placeholder/dialect translation: a
sqlite3-like adapter (implicit transactions before writes, rows by index and name),
DDL type mapping (identity, BIGINT, DOUBLE PRECISION, `TEXT COLLATE "C"` so ordering
matches SQLite) and SQLite-format `CURRENT_TIMESTAMP` text. All tables, indexes and
additive migrations run on both; schema setup takes an advisory lock. Raw SQL in
`daily.py`, `backups.py` and `agents/` moved into named repository methods
(`INSERT OR IGNORE/REPLACE` became `ON CONFLICT`); `agent_seen` joined the main
schema. New `app_config` table with `get_config`/`set_config`, CLI
`config-push`/`config-show` (structure only), and DB fallback for profile and
searches when the file is absent. Postgres backups are JSON exports of all tables.

Verified locally on PostgreSQL 16.15: SQLite mode **201 passed, 9 skipped**
(Postgres cases of the new dual-backend tests); Postgres mode
(`JOB_RADAR_TEST_DATABASE_URL`, every test on its own schema) **210 passed**, of
which 3 `sqlite_only` tests (PRAGMA/legacy-file migration) stay on SQLite. The same
210 passed on an ICU `en-US` collation database. Replay of identical direct and
email observations on Postgres: 0 inserted, 0 changed, 3 unchanged, no new
observation rows; a repeated `daily` cycle: 0 inserted, 0 changed. Eight parallel
processes initializing one fresh schema and writing the ledger finished without
errors (revision 8). Ruff passed. CI gained a `test-postgres` job with a Postgres 16
service. No network calls to job sites, Telegram or AI were made. Not yet verified:
a live Neon database and the pooled (PgBouncer) endpoint; prepared statements are
disabled for that case.

## M3 triage + M4 company scout — 2026-12-18

Implemented with fake providers only (no paid AI, network or Telegram calls):
`agents/triage.py` (review rows with full description → validated `TriageResult`,
cache `triage_results`, per-run call/cost caps, 24h failure cooldown,
`effective_status` that never promotes hard-rule or expired rows),
`daily --triage-limit/--triage-max-cost` with a `triage` run stage, triage columns
in JSON/Excel and digest; `agents/scout.py` (weekly proposals, deterministic
`verify_board` checks, atomic capped `--scout-auto-add` to the companies YAML,
report + Telegram via outbox) wired into `crew`; optional `OPENAI_BASE_URL`;
`ai_spend_ledger` with the `AI_DAILY_BUDGET_USD` guard for daily and crew.
Observed: **217 tests passed** (189 before, +28 new) and Ruff passed. Not yet
verified live: real triage quality/cost, scout proposals against the real ATS
module (`job_radar.sources.ats`, built in parallel), Postgres execution of the
new tables.

## Production launch checkpoint — 2026-11-05

Minimal hardening adds cross-day vacancy alert identities, isolated score/config
failures, noninteractive Gmail, bounded AI input/output/timeout/retries, safe
provider errors, separate hours evidence, 24h failed-score cooldown and complete
run statistics. **174 tests passed** and Ruff passed. No AI agents added.

Live isolated checks: both boards returned 5 jobs; Gmail recovered using the
existing alternate token (private default updated). All-source run: 37 observations,
34 unique records, 19 scoring-eligible. Process replay: 0 new, 0 changed,
37 unchanged. Two explicitly approved scores succeeded for $0.00120790 total,
0 AI-shortlisted; the separate rule-only run had 22 review candidates. One daily
Telegram summary was acknowledged, later runs did not send a second message.
Restore copy: integrity ok, 34 records, outbox preserved; Applied/Skipped persisted
after reopen with two idempotent events, without changing actual application state.

See [detailed verified findings and limits](PRODUCTION_AUDIT.md) and the
[Ubuntu runbook](PRODUCTION_RUNBOOK.md). Configuration is prepared only; no remote
host was modified, no timer enabled, and production readiness is not claimed.

## Startup recovery — 2026-11-05

The user's interrupted tracebacks stopped while importing OpenAI/Pydantic and
BeautifulSoup from the old Documents virtualenv, before the corresponding HTTP
requests. They do not establish a Telegram or source-network failure. The exact
cause of the slow local file reads has not been established.

Telegram connection checks and daily collection now avoid eager AI SDK/schema
imports. The CLI prints startup and collection-stage progress. `scripts/setup.sh`
installs a separate persistent runtime, bytecode and Chromium under
`~/.cache/job-radar`; `bin/job-radar` selects it without shell activation or a
manual PYTHONPATH. Existing private files and the old virtualenv are preserved.

Verified with the new runtime:

- **157 tests passed**, including fresh-process guards against AI imports during
  connection checks and daily module startup; Ruff passed.
- `./bin/job-radar telegram-check`: bot and chat verified, no message sent.
- Playwright `daily`, no email, one page/job per source, no details/AI/Telegram:
  karriere.at and LinkedIn both succeeded; two source rows inserted, one eligible
  and one rejected. Excel, JSON report and SQLite backup were produced under
  ignored `outputs/startup-fix-check/`.

Real Telegram delivery and unattended deployment acceptance remain pending.

## Checkpoint 1 — existing email path verified

User-operated live commands:

```text
backfill --days 10 --limit 5
Fetched emails: 5
Unique jobs: 24
Inserted: 24; updated: 0

screen
Screened: 24; eligible: 11; review: 5; rejected: 8

stats
Total: 24
indeed: 16
linkedin: 8

run --days 10 --dry-run --no-telegram
Run 1 success: emails=103; new=114; changed=0; screened=0; semantic=0;
enriched=0; scored=0; score_cache_hits=0; drafts=0; draft_cache_hits=0;
telegram=0; failed=0; estimated_cost_usd=0.000000
```

Confirmed: Gmail authorization/read access, both existing email layouts, source
extraction, SQLite writes and screening on the 24 saved jobs, plus the full dry-run
ingestion/classification path. `new=114` is a dry-run insertion estimate for the
database used in that command; it does not mean those rows were saved. These logs
do not establish that both invocations used the same database/environment.

Additional local replay check: copy `data/test-run.db` using SQLite backup, rebuild
the 24 existing `Job` inputs, and upsert into the disposable copy. Result:
`inserted=0`, `changed=0`, `unchanged=24`, database remains 24 rows. The original
test database is unchanged. This verifies source-key idempotence for saved inputs,
not every possible email layout or cross-source semantic match.

Earlier checks on a separate existing database: 114 source rows, integrity check
`ok`; local screening, queue generation, JSON/CSV export and three Telegram-card
previews succeeded. Read-only Telegram `getMe`/`getChat` succeeded. These checks
did not send a new Telegram message or make a paid AI call.

Existing runtime includes HTTP description enrichment, AI scoring/drafting and
Telegram sending/callback code with automated tests. Their existence is distinct
from a fresh live end-to-end run after reauthorization.

## Checkpoint 2 — first direct source probe implemented

Implemented `scrape --source karriere`, independent of Gmail and SQLite:

- Source-neutral `SourceVacancy` and bounded `CollectionBatch` records.
- Deterministic karriere.at first-page card parser with native numeric IDs,
  canonical URLs, title/company/location/snippet and UTC observation time.
- Optional Playwright Chromium transport and existing HTTP transport.
- JSON output with schema version, acquisition transport, counts and outcome.
- Distinct empty, blocked, rate-limited, partial and failed outcomes. Unknown
  layouts fail rather than pretending no vacancies exist. Partial/failure outcomes
  exit nonzero, retaining valid records and diagnostics in JSON.
- No invented email metadata, database writes, LLM calls or notifications.
- Browser cleanup on navigation failure, navigation timeouts and fixture tests.

Bounded live smoke checks for `python` / `wien`, `limit=5`:

| Transport | HTTP | Cards seen | Jobs returned | Invalid cards | Result |
| --- | --- | --- | --- | --- | --- |
| Playwright Chromium | 200 | 15 | 5 | 0 | success |
| HTTP | 200 | 15 | 5 | 0 | success |

The same five native IDs were returned by both routes. Each sample had five unique
source keys, with no missing titles, companies or locations. This proves bounded
retrieval and extraction at this moment, not complete site coverage or future
selector stability. `coverage_complete=false` is deliberate: only page one is
read, and output is limited. Search snippets remain snippets, not full job text.

Verification after implementation: **105 tests passed**, Ruff passed, and
`git diff --check` passed. Browser binaries and probe results are under ignored
`outputs/`; no credentials or personal emails were added to fixtures.

## Remaining work, in small verifiable steps

The user confirmed the karriere.at Playwright JSON: five valid records, HTTP 200,
15 cards seen, zero invalid cards, reported total 131, incomplete coverage. This
completes the manual first-source probe checkpoint. Raw Senior/Lead results are
expected because this command does not yet run screening.

1. User runs the LinkedIn five-job probe below and inspects JSON fields and links.
2. Add bounded pagination for the two sources, with repeat detection and page tests.
3. Fetch detail pages and validate full-description extraction separately.
4. Add generic observation persistence and provenance without fake email fields;
   integrate both sources into a separate test database and replay to prove
   no duplicate inserts. The source-neutral probe model alone is not persistence.
5. Fix audited lifecycle issues before production use: closed duplicate versus
   active listing, successful-cache freshness, and outdated-rule rescreening.
6. Then evaluate StepStone/Indeed and add application ledger/Excel synchronization,
   fresh bounded AI/Telegram delivery checks, and unattended deployment.

Still pending: full multi-source runner, durable per-query checkpoints, full
karriere descriptions, independent application event ledger, workbook import and
export integration, daily scheduler, notification outbox, monitoring and backups.
The Excel file created earlier is an empty control template, not a connected DB
view. No automatic application submission exists.

## Checkpoint 3 — LinkedIn public search probe implemented

Added `scrape --source linkedin`, reusing the existing HTTP/Playwright transports
and source-neutral batch schema. No new scraper dependency or account session is
required. Both sources remain independent of Gmail, with separate default output
files and appropriate location defaults.

Implemented native ID extraction and cross-checking against card URNs, tracking
removal, shared email/direct canonical URLs, optional publication dates, exact
versus lower-bound result counts, missing-description labeling and explicit
blocked/rate-limited/layout-failure outcomes. Fixtures use synthetic job text.

Live smoke results, `python` / `Vienna, Austria`, `limit=5`:

- Public HTTP search returned HTTP 200. The downloaded page parsed to five jobs
  from 60 cards, zero invalid cards, five unique IDs and no missing title/company/
  location in the sample. The reported `1,000+` is recorded as a lower bound.
- Playwright Chromium independently returned `status=success`, five jobs from
  60 cards, zero invalid cards. No account login, database writes, paid AI calls
  or Telegram messages were involved.
- Automated tests verify email/direct identity compatibility, duplicate cards,
  missing optional fields, mismatched URN/link IDs, untrusted hosts, blocked/login
  pages, redirects, empty results, rate limits, query encoding, CLI routing and
  source-specific output paths.

After this change: **127 tests passed**, Ruff passed, `git diff --check` passed.
Full descriptions, pagination, source-neutral database persistence and daily
integration still remain pending. This checkpoint establishes one successful
bounded public search, not a promise of ongoing unattended LinkedIn availability.

## Checkpoint 4 — saved searches and multi-source daily cycle

This checkpoint supersedes earlier pending-feature lists above.

Implemented:

- Paste a filtered URL with `scrape --url`, or save it with `search-add` for a
  multi-source daily run. Public host/path validation preserves filters and
  removes tracking. Configuration and output paths are documented in
  [OPERATIONS.md](OPERATIONS.md).
- Bounded pagination, duplicate-page detection, partial-result preservation,
  navigation/request limits and separately bounded full-description retrieval.
  karriere.at uses load-more; LinkedIn uses public frontend HTML continuation.
- Real generic timestamps/provenance with empty email metadata for direct-only
  records. Native IDs share storage across email/direct routes. Missing values
  do not erase better existing fields. Source changes preserve application events.
- The new `daily` cycle attempts email and each source independently, screens
  current full requirements, exports JSON/Excel/Telegram preview and creates a
  consistent SQLite backup. Paid scoring and Telegram delivery are explicit flags.
- An independent application ledger supports idempotent user-confirmed actions,
  optimistic revisions, daily Telegram buttons and controlled Excel status import.
  Input workbooks are archived before regeneration; stale/duplicate/formula edits
  are rejected with receipts. Website text exports as literal spreadsheet data.
- Telegram connect/check commands validate access without sending by default.
  Credentials are saved privately, and callback events are replay-safe. Daily
  notification state prevents acknowledged duplicates and exposes unknown sends.
- Fixed any-expired-member group suppression, added successful-enrichment TTL
  and refresh, retained stale content after transient failure, and rescreened
  outdated rules. Existing scores/drafts/deliveries survive additive migrations.
- Linux daily timer and callback service examples are supplied. Local backups
  retain seven snapshots. Production hosting, external monitoring, off-host backup
  storage and seven-day unattended acceptance are not configured or proven.

Observed live checks (no paid AI and no Telegram messages):

| Check | Result |
| --- | --- |
| karriere.at pagination/details | 2 pages, 25 returned jobs, 1 full description, success |
| LinkedIn pagination/details | 2 portions, 65 returned jobs, 1 full description, success |
| Combined initial clean-environment run | Gmail 5 emails + LinkedIn 5 jobs persisted; karriere timeout yielded partial report; 29 inserted, Excel and backup produced |
| Recovery run via HTTP | Both searches successful, Gmail 5 emails; 5 new karriere rows, 32 unchanged observations; success |
| Replay after recovery | 0 inserted, 0 changed, 37 unchanged observations; both searches and email successful |
| Telegram connection | Bot and intended chat access verified read-only; nothing sent |

Source/observation counts differ from unique vacancy counts; the replay's 37
unchanged inputs include repeated appearances. Replays never imply complete site
coverage. The LinkedIn UI initially appended duplicate results; the repeat guard
reported partial rather than hiding that behavior, before continuation was fixed.

Validation: clean dependency installation succeeded; **154 tests passed** and
Ruff passed. The established core Ruff rule set is explicit to keep checks stable
across releases. Slow local bytecode imports required a separate temporary
verification environment; no workaround path is a production dependency.

The public GitHub snapshot excludes the populated candidate profile and generated
egg-info. A blank profile example and CI setup are included; the actual profile
remains local. Public publication starts from a clean root commit so private
profile contents from the original development history are not uploaded. That
original history is retained in the local master branch.

Remaining acceptance: user review of Excel import and real Telegram delivery,
deployment to a chosen persistent host, restore/off-host monitoring setup and a
seven-day unattended run. Source-query cursor resume and more conservative fuzzy
repost matching remain future work. Automatic application submission is absent.

## M2 — company career boards via official ATS APIs — 2026-12-18

Implemented `sources/ats.py` (Greenhouse, Lever incl. EU instance, Ashby,
SmartRecruiters with bounded pagination, Recruitee, Personio XML), the
`companies.py` watchlist (`data/companies.yaml`, max 100 enabled), `daily`
integration (each board is an independent `ats://` source with its own status) and
`ats-verify`. Descriptions arrive with the listing; enrichment now resolves the
detail adapter before any request, so board rows cost no detail fetch and keep
their text on refresh. `ingest_observations` reads the job table once per batch
instead of once per described item.

Verification: synthetic fixtures for every ATS (normal, empty, schema-changed,
malformed, HTTP 401/403/404/429/503, transport error, cross-host redirect, geo
filter, HTML-to-text, tracking parameters, company-scoped IDs, XML entity
rejection), idempotent replay through `ingest_observations` (10 inserted, then
0 inserted / 0 changed / 10 unchanged) and a `daily_cycle` run with two working
boards and one 404 board. **305 tests passed** (189 before, 116 new) and Ruff
passed.

Not verified: no real ATS host was reachable from the development sandbox, so no
live board was fetched. Run `ats-verify` on a few real boards before enabling
them; record the result here and add a fixture for any response that differs
from the documented schema.
