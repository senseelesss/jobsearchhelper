# Production audit

Current production target: Vercel (one FastAPI function, Vercel Schedules) with
Neon Postgres — see [MVP.md](MVP.md) and [DEPLOY_VERCEL.md](DEPLOY_VERCEL.md). The
2026-11-05 audit further below covers the earlier local/Ubuntu self-hosted path and
is kept as a historical record.

## Security review — Vercel production (2026-12-18)

Scope: everything added since `261e3ba` (Postgres layer, ATS sources, triage/scout,
FastAPI app, stages, leases, webhook, health, export links, packaging) plus the
surfaces they reuse (HTTP client, Telegram transport, prompts). Method: code
review, regression tests (`tests/test_security.py`, `tests/test_http.py`,
`tests/test_serverless.py`) and a local uvicorn smoke run against PostgreSQL with
external credentials unset. Nothing was deployed; no calls were made to job sites,
Telegram, Gmail, Vercel or AI.

### Findings and fixes

| # | Severity | Finding | Status |
| --- | --- | --- | --- |
| 1 | Medium | Redirect-based SSRF: `HttpClient` followed redirects to any host (loopback, link-local metadata, the Lambda runtime API) before the ATS/search code compared the final host | **Fixed**: start URLs and every redirect target must be public HTTP(S) DNS names (no IP literals, `localhost`, `.local/.internal`, credentials); refused redirects are not retried |
| 2 | Medium | Privacy: the weekly Telegram backup (on by default) shipped the private profile and full database to Telegram's cloud | **Fixed**: opt-in `JOB_RADAR_TELEGRAM_BACKUP=true`; Neon point-in-time recovery is the primary backup |
| 3 | Low | `/api/export.xlsx` with a non-ASCII `sig` raised `TypeError` in `hmac.compare_digest(str, str)` → 500 | **Fixed**: ASCII/length validation and bytes comparison → 403 |
| 4 | Low | Public `/api/health` exposed operational detail (last collect time, failing stage names, outbox counts) | **Fixed**: public body is `status` + names of failing checks; full checks need the cron Bearer (also in `/api/status`) |
| 5 | Low | Webhook parsed bodies of any size | **Fixed**: 64 KB cap → 413 before JSON parsing (after the secret check); `update_id` must be a real integer |
| 6 | Low | Webhook without `TELEGRAM_BOT_TOKEN` failed after receipt, so each update was lost after one retry | **Fixed**: 503 before claiming the update; Telegram retries until configured |
| 7 | Low | Unhandled exceptions (e.g. invalid `DATABASE_URL` in settings) used the framework's plain 500 | **Fixed**: global handler returns `{"error": "internal error"}` and logs only the exception type |
| 8 | Low | Prompt injection: the draft prompt did not mark vacancy text as untrusted; coach keywords were URL-quoted with `/` kept; card URL buttons accepted any scheme | **Fixed**: draft prompt v2 (`application-draft-v2-untrusted-vacancy`, cached drafts regenerate), full percent-encoding of keywords, URL buttons only for http(s) |
| 9 | Info | `.gitignore` covered `.env`/`.env.local` only | **Fixed**: `.env.*` (except `.env.example`), `*.db`; `.vercelignore` already excluded `.env*`, `data/`, `secrets/`, `outputs/`, `*.db`, tests |

### Reviewed without changes

- **Endpoint auth:** cron and `/api/status` require `Authorization: Bearer
  $CRON_SECRET` (constant-time, refused with 503 when unset); webhook requires the
  `X-Telegram-Bot-Api-Secret-Token` header (constant-time) and processes only the
  configured `TELEGRAM_CHAT_ID`; `/docs`, `/redoc`, `/openapi.json` are disabled;
  responses are `Cache-Control: no-store`; error bodies carry safe labels only.
- **Export links:** HMAC-SHA256 over the expiry, 7-day TTL, never honoured more than
  8 days ahead, key `EXPORT_SIGNING_KEY` or domain-separated from `CRON_SECRET`.
  Tampering with `exp`/`sig` → 403. *Accepted risk:* a link is a bearer capability
  that can be replayed until it expires and appears in Vercel request logs (project
  members only); rotating the signing key revokes all links.
- **Webhook idempotency:** `update_id` claim (`processing/done/failed/abandoned`),
  one retry then abandon; Applied/Skip go through the ledger keyed by
  `telegram:<callback id>`, so redeliveries and concurrent duplicates are replays.
  Callback data must match strict patterns (`applyjob|skipjob:<key>`,
  `cover|applied|skipped:semantic-<hex>`); injected values only produce
  "Unknown action"/"Vacancy unavailable". Use a private chat: in a group every
  member of `TELEGRAM_CHAT_ID` could press the buttons.
- **SQL:** all values are bound parameters; `db.translate_sql` only rewrites
  placeholders outside quoted literals. Interpolated identifiers come from code
  constants (migration column maps, fixed table lists, `GREATEST/MAX`), and backup
  table names from the catalogue are quoted. The schema-version shortcut re-checks
  under `pg_advisory_xact_lock`, so concurrent cold starts run DDL once; a rollback
  to older code re-runs the additive setup harmlessly. Leases: one atomic upsert
  takes only an expired lease; release deletes only the caller's owner row; TTL
  330 s exceeds the 300 s function limit (clock skew between instances is
  tolerated by that margin).
- **ATS URLs:** slugs are validated (`[A-Za-z0-9][A-Za-z0-9._-]{0,99}`; Recruitee and
  Personio slugs must be DNS labels) and percent-encoded into fixed vendor hosts;
  responses from another host or over non-HTTPS are failures. Personio XML with
  `DOCTYPE`/`ENTITY` is refused before parsing, and documents are size-capped.
  Saved search URLs are limited to karriere.at/LinkedIn HTTPS search paths.
- **Model output:** triage, score, draft, coach and scout answers are strict
  Pydantic schemas (`extra="forbid"`, literals, bounded fields). Agents never apply
  or message employers. Scout proposals become watchlist entries only after a
  deterministic ATS API probe (`success` and ≥ 1 Austria posting), capped per run
  and in total, and only with `JOB_RADAR_SCOUT_AUTO_ADD=true`; coach searches pass
  `validate_search_url`. Triage never promotes hard-rule rejections.
- **Telegram output:** plain text (no `parse_mode`), so vacancy text cannot inject
  markup; messages and callback data are length-bounded.
- **Secrets and PII:** logs are one JSON line with stage/status/counts; errors are
  exception type labels; Gmail/Telegram/OpenAI errors never include bodies or
  tokens; `gmail-token-export` prints the token only to stdout with a warning;
  `telegram-webhook-info` prints the host only. `git grep` of tracked files and
  fixtures found no real e-mail addresses, tokens, keys or chat IDs (only
  placeholders such as `user:password@host` and synthetic fixtures).

### Residual risks (live-only or accepted)

- Not verified live: Vercel build/dependency resolution and FastAPI entrypoint
  detection, schedule delivery with the Bearer header on `path` targets, Hobby
  jitter, Neon pooled connections, Telegram webhook delivery, Gmail refresh from
  `GMAIL_TOKEN_JSON` (and the 7-day expiry of OAuth apps left in *Testing*), real
  stage durations, LinkedIn/karriere reachability from Vercel IPs.
- `path` schedule targets are publicly reachable and depend on `CRON_SECRET`
  strength; a 32-byte random value is required in practice.
- DNS rebinding is not covered by the SSRF guard (it checks names, not resolved
  addresses); the start hosts are fixed vendor domains, so exposure is limited.
- Model output is shown to the owner (cover letters, triage reasons); a manipulated
  vacancy can still influence that text. Nothing is sent to employers automatically.
- Ambiguous Telegram deliveries (`unknown`) need manual reconciliation (runbook).

## Historical: local/Ubuntu launch audit — 2026-11-05

> Historical record of the self-hosted (SQLite, Ubuntu/systemd) path. Statements
> below about an Ubuntu host, single-machine SQLite persistence, missing off-host
> backups and dead-man monitoring describe that path; for the Vercel production
> target they are superseded by Neon PITR, Vercel Schedules, `/api/health` with an
> external monitor and the security review above.

Scope: existing Python/SQLite MVP, local live checks and prepared Ubuntu deployment.
No agent, new source, host provisioning or remote infrastructure changes.
Initial baseline: 157 tests passed. Findings below distinguish observed behaviour
from target-host assumptions. Deployment instructions: `PRODUCTION_RUNBOOK.md`.
Final verification: **174 tests passed**, both in the working project and in a
separate publishable copy using the blank profile template; Ruff, shell syntax
and diff whitespace checks passed. Ubuntu/systemd execution remains untested.

### Three highest-priority findings at entry

1. Daily notification identity was chat+day only. Every next day selected the same
   unresolved vacancies again. Fixed with additive per-chat native/semantic alert
   reservations linked to the durable outbox; same-day payload remains immutable.
2. Production service did not enable scoring; SDK defaults had no explicit output
   or input payload bound. Raw scoring/drafting exception strings could expose
   request content. Working-hours uncertainty had no separate review field.
   Fixed request bounds, safe errors, score failure states/retry cooldown and
   separate hours evidence. No drafts are required or generated by `daily`.
3. Unattended hosting was an example, not an installed service. Token refresh,
   writable state paths, callbacks and recovery required a concrete runbook.
   Units and configurable bounded launcher are prepared. Deployment is still
   pending approval and actual Ubuntu verification.

### What already worked and was retained

- Gmail readonly API, deterministic LinkedIn/Indeed email extraction, source-native
  keys, field-preserving upserts, observations and older-email overwrite protection.
- Independent LinkedIn/karriere public searches with Playwright/HTTP, bounded pages,
  details, repeat detection and typed blocked/partial outcomes. Login-wall bypass
  and automatic login are not implemented.
- Versioned rules, lifecycle-aware canonical selection, full/snippet confidence,
  cached structured AI scores, application ledger/revisions, Excel export/import.
- Daily outbox, safe Telegram transport error labels, callback offsets, SQLite WAL,
  busy timeout, run lock, additive migrations and consistent local backups.

### Hardening and verified implementation findings

| Area | Verified behaviour after changes | Remaining limit |
| --- | --- | --- |
| Failure isolation | Email fetch/individual parse errors, one direct-source exception, scoring setup/provider errors and Excel import/export failures leave other stages available; error summary still attempted | Process termination, unwritable disk/DB, invalid global numeric settings can prevent completion; journal/host supervision must catch these |
| Gmail | Noninteractive daily never opens consent browser; bounded transport and 120s between-message budget; valid messages committed before later failure | 10-day lookback and email limit are not a durable cursor; high volume/outages require backfill |
| Dedup | Native board IDs unify email/direct collection; exact normalized title/company/location groups collapse exact semantic duplicates | Wien/Vienna aliases, reposted new IDs and missing metadata can still evade or over-group semantic matching; no fuzzy/repost guarantee |
| AI | Daily selects active eligible/unapplied roles; successful caches survive failures; separate score_status; failed inputs retry after 24h under call budget | Ranking quality is not validated by two calls; no hidden automatic model migration; manual repeated runs can spend another run budget |
| Hours | part_time_available/full_time_only/unknown plus evidence in JSON/Excel; unknown hours do not reduce technical score; explicit full-time-only excluded from alerts | Conservative regex evidence, not a verified contract or complete language parser; a generic full-time mention remains unknown |
| Alerts | Only never-alerted shortlist items; native+semantic identities survive canonical/title changes; legacy digest text checked on upgrade; overflow remains unsent | At most 8 items in one bounded daily message; later-day identity tested synthetically, not by waiting a real day |
| Telegram retries | Definitive 4xx rejection leaves pending; transport timeout/crash leaves unknown; no blind resend; unknown surfaced later | Exactly-once remote+SQLite delivery is impossible; old-day pending/unknown recovery requires operator reconciliation |
| Applications | Applied/Skipped stored independently of delivery and excluded from scoring/alerts; source refresh does not erase them | Live human callback interaction still needs a press/restart check on deployed host; private-chat use is intended |
| Run history | Counters/errors in SQLite, per-source stage states, atomic latest/per-run JSON reports, interrupted prior run marked on next start | If host dies, it cannot send its own daily warning; external heartbeat is not provisioned |
| Persistence | Shared local DB, WAL, independent file lock; seven consistent backup snapshots and restore integrity check | Single-machine disk loss requires private off-host backups; no replication/automated off-host transfer |
| Secrets | Ignored env/profile/tokens/DB/output; CLI and units use private umask; API exception bodies not serialized; model requests set store=false | Existing old files may retain old permissions; audit/change them on migration; store=false is not a zero-retention guarantee |

Legacy email-only `run` and `telegram-send` remain available but are not the chosen
production path. Do not schedule them alongside `daily`: they have separate
notification behavior and the old send-then-save path can duplicate after a crash.
The new daily path consults acknowledged legacy deliveries; the reverse path is
not a cross-scheduler duplicate guarantee. No architecture rewrite was attempted.

### LLM reliability and costs

The existing `gpt-5.4-nano` remains selectable. Current official documentation lists
$0.20 per million input tokens and $1.25 per million output tokens, and marks the
model page deprecated. The configured alias did work in this account during the
smoke test. Future availability is not assumed.
[Official model/pricing page](https://developers.openai.com/api/docs/models/gpt-5.4-nano).

Structured Pydantic output validates score/recommendation/confidence. Incomplete
requirements force provisional=true and low confidence locally. Prompt v3 makes
hours separate, treats vacancy text as untrusted, and avoids candidate contact
information in output. Cache version changes intentionally invalidate old prompt
results but preserve historical rows.

Default explicit request bounds: timeout 30s, zero SDK retries, 1,200 output tokens,
48,000 UTF-8 payload bytes. Production launch default: 5 candidate attempts/run,
configurable 0–25. Oversize/malformed/failed responses remain failed and visible;
there is no unlimited retry loop or drafting cost in daily. Successful-response
usage is counted. Errors without usage can incur unreported charges, so the
estimate is not a billing guarantee or dollar ceiling. No live failures were
forced against the paid API.

### Live evidence (local macOS, isolated ignored DB)

Artifacts: `outputs/production-launch-smoke/`, per-run reports `runs/run-N.json`.
They contain private operational data and are intentionally not committed.

| Run | Observed outcome |
| --- | --- |
| 1: default Gmail token, websites, rule-only Telegram | Gmail invalid_grant; karriere 5 + LinkedIn 5 saved; 10 unique; 5 rule shortlist; Telegram acknowledged one digest with 5 items; partial correctly reported |
| 2: websites replay, email disabled, two approved paid scores | 0 new/changed, 10 unchanged; 5 eligible; 2 scores succeeded, 0 failed, 3 deferred by budget; 0 AI shortlist; estimated cost $0.00120790; no second digest; success |
| 3: existing alternate Gmail token, all sources, scoring disabled | Gmail 5 emails/27 observations + 5 karriere + 5 LinkedIn; 37 observations, 24 new, 13 unchanged; 34 source rows/34 exact semantic groups total; 19 scoring-eligible; 22 rule shortlist; no source errors; success |
| 4: new process, all sources and verified token, scoring disabled | 37 observations, 0 new, 0 changed, 37 unchanged; still 34 unique; same scoring/application/outbox state; no duplicate digest; success |

The working alternate Gmail token was selected in the ignored local env file;
the revoked default token was preserved. The owner explicitly approved at most
two scoring requests after automatic approval review required consent for sharing
profile/vacancy content with OpenAI. Exactly two such requests were made. No raw
email messages or keys were sent to the model.

Do not combine the shortlist numbers: 22 is the broad rule-based review queue
with AI disabled; 0 is the shortlist from the two evaluated jobs with AI enabled.
Seventeen scoring-eligible jobs remained unscored after the Gmail collection.
The scoring run was separate from the all-source run to respect the two-call
approval budget. The final replay did not perform paid scoring.

Restore drill: a consistent snapshot reopened with quick_check=ok, 34 source rows
and one acknowledged outbox row. Applied and Skipped actions were added **only to
a disposable restored copy**; reopening retained both and replay created no extra
event (2 events total). The real smoke DB was not marked as applied during testing.

A scan compared publishable working files and both public-branch historical
commits against configured API/bot secrets and primary candidate contact fields:
no matches. This is a targeted scan, not proof of absence of every possible secret.
The original private local master history is outside this public branch and must
never be pushed with --all/mirror. Current CI contains no live keys or private DB
artifacts; its blank candidate profile is a template only.

### Assumptions and outstanding launch gates

- No Ubuntu host has been selected/accessed or modified. Python 3.12 dependencies,
  Chromium OS libraries, board access from that IP, systemd verify/runtime,
  persistent disk permissions and reboot/catch-up need verification there.
- Configured credentials working on macOS do not prove indefinite unattended
  OAuth refresh or target-host API availability. Use the verified token privately.
- Telegram API acknowledgement proves remote acceptance, not that a human read it.
  No live button press was fabricated. Callback idempotence is covered by tests.
- A complete all-source local collection, real scoring, real Telegram delivery and
  restart replay have each been observed; a single all-source+AI run on the final
  host, scheduled operation and seven consecutive days have not.
- Off-host backup automation and independent dead-man monitoring are not installed.
  These limitations must remain visible at handoff.

Local launch candidate verified; **not production-ready/unattended yet**.
Follow the runbook on an approved persistent host and complete the host gates.
