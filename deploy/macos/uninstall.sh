#!/bin/sh
# Stop and remove the LaunchAgents. Private state in ~/.job-radar is kept.
set -eu
for name in autopilot callbacks; do
  launchctl bootout "gui/$(id -u)/com.jobradar.$name" 2>/dev/null || true
  rm -f "$HOME/Library/LaunchAgents/com.jobradar.$name.plist"
done
echo "Job Radar LaunchAgents removed; ~/.job-radar kept."
