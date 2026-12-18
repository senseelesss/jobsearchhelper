# Agent crew and autopilot

Goal: the job search runs passively. The owner only reviews Telegram messages,
sends applications, and presses **Applied**.

| Agent | When | What it does | Paid AI |
| --- | --- | --- | --- |
| Scout (`daily`) | every run | Gmail alerts + saved LinkedIn/karriere.at searches, dedupe, screening | no |
| Analyst (`daily --score-limit`) | every run | Structured match score for new eligible roles | yes, bounded |
| Writer (`crew`) | every run | Cover letter + recruiter message for the best new matches (≥60 or apply/strong_apply), sent once to Telegram with Applied/Skip buttons | yes, `--writer-limit` |
| Inbox (`crew`) | every run | Reads recent non-alert Gmail replies, classifies them with deterministic DE/EN rules (acknowledgement, interview, rejection, offer), updates the application ledger when exactly one tracked company matches, pings Telegram | no |
| Coach (`crew`) | weekly | Funnel stats, recurring skill gaps, up to 3 new search phrases; with `--coach-auto-add` it appends them to the searches file (enabled while ≤8 searches) | yes, one call |

Safety rules kept from the MVP:

- No automatic application submission and no messages to employers.
- Email bodies never leave the machine: the inbox agent is rule-based.
- Automatic ledger changes only move forward (`not_applied/saved → applied →
  interview → rejected/offer`) and never override `offer`, `withdrawn` or `skipped`.
- Every Telegram message goes through `notification_outbox`; a crash leaves an
  `unknown` entry rather than a duplicate send.
- Each agent fails independently; `output/crew-report.json` records the outcome.

## Commands

```bash
job-radar crew --database data/jobs.db --telegram            # all agents
job-radar crew --no-ai --no-inbox                            # rule-only dry run, no Telegram
job-radar crew --coach-now --coach-auto-add --telegram       # force weekly coach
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
