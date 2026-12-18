#!/bin/sh
# Invoked by systemd; secret values remain in the environment, not argv.
# Runs the deterministic daily cycle, then the agent crew (writer, inbox, coach).
set -u
umask 077
PY=/opt/job-radar/.venv/bin/python
DB="${JOB_RADAR_DB:-/var/lib/job-radar/jobs.db}"
SEARCHES="${JOB_RADAR_SEARCHES:-/etc/job-radar-searches.yaml}"
OUT="${JOB_RADAR_OUTPUT:-/var/lib/job-radar/output}"
"$PY" -u -m job_radar.cli daily \
  --searches "$SEARCHES" --database "$DB" --output "$OUT" \
  --pages "${JOB_RADAR_PAGES:-2}" \
  --limit "${JOB_RADAR_SOURCE_LIMIT:-25}" \
  --details "${JOB_RADAR_DETAILS:-5}" \
  --email-limit "${JOB_RADAR_EMAIL_LIMIT:-100}" \
  --score-limit "${JOB_RADAR_SCORE_LIMIT:-5}" --telegram
daily_status=$?
# The coach only proposes searches here: /etc is not writable by the service user.
"$PY" -u -m job_radar.cli crew --searches "$SEARCHES" --database "$DB" --output "$OUT" \
  --writer-limit "${JOB_RADAR_WRITER_LIMIT:-3}" --telegram
crew_status=$?
[ "$daily_status" -eq 0 ] && [ "$crew_status" -eq 0 ]
