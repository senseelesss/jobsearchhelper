#!/bin/sh
# One autopilot cycle: deterministic collection + scoring, then the agent crew.
# Runs from the private state directory so .env and data/ resolve there.
set -u
umask 077
STATE_DIR=${JOB_RADAR_HOME:-"$HOME/.job-radar"}
PY="$STATE_DIR/venv/bin/python"
cd "$STATE_DIR" || exit 1
export PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH:-"$STATE_DIR/browsers"}
export PYTHONUNBUFFERED=1
DB=${JOB_RADAR_DB:-"$STATE_DIR/data/jobs.db"}
SEARCHES=${JOB_RADAR_SEARCHES:-"$STATE_DIR/data/searches.yaml"}
OUT=${JOB_RADAR_OUTPUT:-"$STATE_DIR/output"}
printf '\n=== Job Radar autopilot %s ===\n' "$(date '+%Y-%m-%d %H:%M:%S')"
"$PY" -m job_radar.cli daily --database "$DB" --searches "$SEARCHES" --output "$OUT" \
  --pages "${JOB_RADAR_PAGES:-2}" --limit "${JOB_RADAR_SOURCE_LIMIT:-25}" \
  --details "${JOB_RADAR_DETAILS:-5}" --email-limit "${JOB_RADAR_EMAIL_LIMIT:-100}" \
  --score-limit "${JOB_RADAR_SCORE_LIMIT:-10}" --telegram
daily_status=$?
"$PY" -m job_radar.cli crew --database "$DB" --searches "$SEARCHES" --output "$OUT" \
  --writer-limit "${JOB_RADAR_WRITER_LIMIT:-3}" --coach-auto-add --telegram
crew_status=$?
printf 'daily=%s crew=%s\n' "$daily_status" "$crew_status"
[ "$daily_status" -eq 0 ] && [ "$crew_status" -eq 0 ]
