# Agent crew and autopilot

Goal: the job search runs passively. The owner only reviews Telegram messages,
sends applications, and presses **Applied**.

| Agent | When | What it does | Paid AI |
| --- | --- | --- | --- |
| Scout (`daily`) | every run | Gmail alerts + saved LinkedIn/karriere.at searches, dedupe, screening | no |
| Analyst (`daily --score-limit`) | every run | Structured match score for new eligible roles | yes, bounded |
| Writer (`crew`) | every run | Cover letter + recruiter message for the best new matches (≥60 or apply/strong_apply), sent once to Telegram with Applied/Skip buttons | yes, `--writer-limit` |
| Inbox (`crew`) | every run | Reads recent non-alert Gmail replies, classifies them with deterministic DE/EN rules (acknowledgement, interview, rejection, offer), updates the application ledger when exactly one tracked company matches, pings Telegram | no |
| Triage (`daily --triage-limit N`) | every run, after screening | Structured second opinion for `review` vacancies with a full description: junior-friendliness, required years, German, hours, location, verdict + reason | yes, `--triage-limit`, `--triage-max-cost` |
| Coach (`crew`) | weekly | Funnel stats, recurring skill gaps, up to 3 new search phrases; with `--coach-auto-add` it appends them to the searches file (enabled while ≤8 searches) | yes, one call |
| Company scout (`crew`) | weekly | Proposes up to 10 Vienna/Austria employers with a guessed ATS and slugs; each board is verified through the public ATS API and kept only if live with ≥1 Austria posting; `--scout-auto-add` appends ≤5 per run to the companies file (cap 100) | yes, one call |

Safety rules kept from the MVP:

- No automatic application submission and no messages to employers.
- Email bodies never leave the machine: the inbox agent is rule-based.
- Automatic ledger changes only move forward (`not_applied/saved → applied →
  interview → rejected/offer`) and never override `offer`, `withdrawn` or `skipped`.
- Every Telegram message goes through `notification_outbox`; a crash leaves an
  `unknown` entry rather than a duplicate send.
- Each agent fails independently; `output/crew-report.json` records the outcome.

## Triage agent (M3)

- Input: only canonical vacancies whose deterministic screening is `review`, with
  `fetch_status=success` and a description, not expired, not already eligible via
  another source. The request contains the public job text (title, company,
  location, description) and a compact target profile (AGENTS.md target plus
  `location`, `target_roles` and `languages` from the private profile). No email
  snippets, URLs, names or contact data are sent. Prompt: `ai/prompts.py`
  (`triage-v1`).
- Output is validated with `TriageResult` (pydantic); schema-invalid or failed
  answers are stored as `failed`, the vacancy stays `review`, and that cache key
  is cooled down for 24 h.
- Cache: `triage_results`, keyed by (description hash, target-profile hash,
  model, prompt version). Per run: `--triage-limit` provider calls and a
  `--triage-max-cost` USD cap (default 0.05).
- Effect: the screening status is never rewritten. `effective_status` uses the
  triage verdict when confidence is medium/high. `eligible` is only granted when
  the row has no hard screening reason, is not expired, and the answer is
  consistent (`junior_friendly`, `location_ok` not false, ≤3 required years).
  Effective-eligible rows are scored and can enter the digest; effective-rejected
  rows leave the alert queue but stay in Excel/JSON (`triage_verdict`,
  `triage_reason`, `effective_status`). The digest shows `AI triage: …` lines.

## Scout agent (M4)

- Weekly (`agent_seen` cadence like the coach; `--scout-now` forces a run). One
  model call returns `ScoutProposals` (name, ATS, ≤3 slugs, reason). Existing
  companies are passed so they are not proposed again.
- Verification is deterministic: slugs must match `[a-z0-9][a-z0-9._-]*`; each
  candidate is checked with `verify_board(ats, slug, instance)` from
  `default_board_verifier()` (uses `job_radar.sources.ats.collect_board`;
  scout is skipped while that module is unavailable). Accepted only with status
  `success` and ≥1 posting whose location names Vienna/Austria.
- Without `--scout-auto-add`, verified boards are only listed in
  `crew-report.json` and one Telegram message. With it, they are appended to
  `--companies` (default `data/companies.yaml`, private) atomically — or, on
  Postgres without that file, to the stored `companies` config — existing
  entries untouched, dedupe by ats+slug, ≤`--scout-max-new` (default 5) per run
  and 100 entries in total.

## AI budget and gateway

- `OPENAI_BASE_URL` points the OpenAI client at a compatible gateway such as
  Vercel AI Gateway; empty keeps api.openai.com.
- `daily` and `crew` wrap the provider in `BudgetedProvider`: every successful
  paid call (scoring, triage, writer drafts, coach, scout) is recorded in
  `ai_spend_ledger` per Europe/Vienna day. With `AI_DAILY_BUDGET_USD` set, no
  further call is made once the day's recorded spend reaches it; scoring,
  drafting and triage stop without marking items failed. Legacy one-off commands
  (`score`, `draft`, `run`) are not budget-guarded.

## Commands

```bash
job-radar crew --database data/jobs.db --telegram            # all agents
job-radar crew --no-ai --no-inbox                            # rule-only dry run, no Telegram
job-radar crew --coach-now --coach-auto-add --telegram       # force weekly coach
job-radar crew --scout-now --companies data/companies.yaml   # force scout, report only
job-radar crew --scout-now --scout-auto-add --telegram       # append verified boards
job-radar daily --no-email --triage-limit 5 --score-limit 3  # triage review roles first
```

## macOS autopilot (current host)

```bash
deploy/macos/install.sh /path/to/working-copy-with-.env
launchctl kickstart gui/$(id -u)/com.jobradar.autopilot   # run once now
tail -f ~/.job-radar/logs/autopilot.log
```

The installer copies the code and the private files (`.env`, `secrets/`,
`data/candidate_profile.yaml`, `data/searches.yaml`, database) into
`~/.job-radar`, outside `~/Documents` where launchd jobs lack file access.
Existing private files are never overwritten. Two LaunchAgents are created:
`com.jobradar.autopilot` (daily at 08:00 and 18:00; a run missed during sleep
starts after wake) and `com.jobradar.callbacks` (Telegram buttons, kept alive).
Tune with `JOB_RADAR_HOURS`, `JOB_RADAR_SCORE_LIMIT`, `JOB_RADAR_WRITER_LIMIT`
in `~/.job-radar/.env`. Remove with `deploy/macos/uninstall.sh`.

## Moving to a VPS later

Follow `PRODUCTION_RUNBOOK.md`; `deploy/run-daily.sh` already runs `daily` and
then `crew`. Copy `~/.job-radar/{.env,secrets,data}` to the server paths over SSH,
then disable the Mac agents with `deploy/macos/uninstall.sh` so only one host
sends messages.
