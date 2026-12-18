#!/bin/sh
# Install Job Radar autopilot as macOS LaunchAgents.
#
# Code and private state are copied to ~/.job-radar (outside Documents, which
# launchd jobs cannot read without extra privacy permissions). Existing private
# files there are never overwritten. Re-run after `git pull` to update the code.
#
#   deploy/macos/install.sh [path-to-existing-working-copy-with-.env-and-data]
set -eu
umask 077
REPO=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
SOURCE=${1:-$REPO}
STATE_DIR=${JOB_RADAR_HOME:-"$HOME/.job-radar"}
AGENTS="$HOME/Library/LaunchAgents"
PYTHON_BIN=${JOB_RADAR_PYTHON:-python3}
HOURS=${JOB_RADAR_HOURS:-"8 18"}

mkdir -p "$STATE_DIR/data" "$STATE_DIR/secrets" "$STATE_DIR/output" "$STATE_DIR/logs" "$AGENTS"
chmod 700 "$STATE_DIR" "$STATE_DIR/secrets"

echo "1/5 Copying code to $STATE_DIR/app"
rm -rf "$STATE_DIR/app.new"
mkdir -p "$STATE_DIR/app.new"
(cd "$REPO" && tar cf - pyproject.toml README.md src deploy candidate_profile.example.yaml) \
  | (cd "$STATE_DIR/app.new" && tar xf -)
rm -rf "$STATE_DIR/app"
mv "$STATE_DIR/app.new" "$STATE_DIR/app"

echo "2/5 Copying private state from $SOURCE (existing files kept)"
copy_once() { [ -e "$1" ] && [ ! -e "$2" ] && cp -p "$1" "$2" && echo "   copied $(basename "$1")" || true; }
copy_once "$SOURCE/.env" "$STATE_DIR/.env"
copy_once "$SOURCE/secrets/credentials.json" "$STATE_DIR/secrets/credentials.json"
copy_once "$SOURCE/secrets/token.json" "$STATE_DIR/secrets/token.json"
copy_once "$SOURCE/data/candidate_profile.yaml" "$STATE_DIR/data/candidate_profile.yaml"
copy_once "$SOURCE/data/searches.yaml" "$STATE_DIR/data/searches.yaml"
if [ ! -e "$STATE_DIR/data/jobs.db" ]; then
  for candidate in "$SOURCE/data/mvp-v1-test.db" "$SOURCE/data/jobs.db"; do
    if [ -e "$candidate" ]; then
      sqlite3 "$candidate" ".backup '$STATE_DIR/data/jobs.db'" && echo "   copied $(basename "$candidate") -> jobs.db"
      break
    fi
  done
fi
[ -e "$STATE_DIR/data/searches.yaml" ] || cp "$REPO/deploy/searches.vienna.example.yaml" "$STATE_DIR/data/searches.yaml"
[ -e "$STATE_DIR/data/candidate_profile.yaml" ] || cp "$REPO/candidate_profile.example.yaml" "$STATE_DIR/data/candidate_profile.yaml"
# Paths inside .env are resolved from the state directory.
if [ -e "$STATE_DIR/.env" ]; then
  sed -i '' -e '/^JOB_RADAR_DB=/d' -e '/^JOB_RADAR_CREDENTIALS=/d' -e '/^JOB_RADAR_TOKEN=/d' \
    -e '/^JOB_RADAR_CANDIDATE_PROFILE=/d' "$STATE_DIR/.env"
fi
cat >> "$STATE_DIR/.env" <<ENV
JOB_RADAR_DB=$STATE_DIR/data/jobs.db
JOB_RADAR_CREDENTIALS=$STATE_DIR/secrets/credentials.json
JOB_RADAR_TOKEN=$STATE_DIR/secrets/token.json
JOB_RADAR_CANDIDATE_PROFILE=$STATE_DIR/data/candidate_profile.yaml
ENV
chmod 600 "$STATE_DIR/.env"

echo "3/5 Installing Python runtime"
[ -x "$STATE_DIR/venv/bin/python" ] || "$PYTHON_BIN" -m venv "$STATE_DIR/venv"
"$STATE_DIR/venv/bin/python" -m pip install --quiet --disable-pip-version-check "$STATE_DIR/app[scraping]"
PLAYWRIGHT_BROWSERS_PATH="$STATE_DIR/browsers" "$STATE_DIR/venv/bin/python" -m playwright install chromium

echo "4/5 Writing LaunchAgents"
intervals=""
for hour in $HOURS; do
  intervals="$intervals<dict><key>Hour</key><integer>$hour</integer><key>Minute</key><integer>0</integer></dict>"
done
cat > "$AGENTS/com.jobradar.autopilot.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.jobradar.autopilot</string>
  <key>ProgramArguments</key><array>
    <string>/bin/sh</string><string>$STATE_DIR/app/deploy/macos/autopilot.sh</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>JOB_RADAR_HOME</key><string>$STATE_DIR</string></dict>
  <key>WorkingDirectory</key><string>$STATE_DIR</string>
  <key>StartCalendarInterval</key><array>$intervals</array>
  <key>StandardOutPath</key><string>$STATE_DIR/logs/autopilot.log</string>
  <key>StandardErrorPath</key><string>$STATE_DIR/logs/autopilot.log</string>
  <key>ProcessType</key><string>Background</string>
</dict></plist>
PLIST
cat > "$AGENTS/com.jobradar.callbacks.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.jobradar.callbacks</string>
  <key>ProgramArguments</key><array>
    <string>$STATE_DIR/venv/bin/python</string><string>-u</string>
    <string>-m</string><string>job_radar.cli</string><string>telegram-poll</string>
  </array>
  <key>WorkingDirectory</key><string>$STATE_DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$STATE_DIR/logs/callbacks.log</string>
  <key>StandardErrorPath</key><string>$STATE_DIR/logs/callbacks.log</string>
  <key>ProcessType</key><string>Background</string>
</dict></plist>
PLIST

echo "5/5 Loading LaunchAgents"
for name in autopilot callbacks; do
  launchctl bootout "gui/$(id -u)/com.jobradar.$name" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$AGENTS/com.jobradar.$name.plist"
done
echo
echo "Installed. Autopilot runs daily at: $HOURS (missed runs start after wake)."
echo "Run once now:   launchctl kickstart gui/$(id -u)/com.jobradar.autopilot"
echo "Logs:           tail -f $STATE_DIR/logs/autopilot.log"
echo "Private state:  $STATE_DIR (.env, secrets/, data/)"
