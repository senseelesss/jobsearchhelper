"""One-line JSON logs for serverless runs. Callers pass counts and safe labels only."""

import json
import sys
from datetime import datetime, timezone


def log_event(event: str, **fields) -> None:
    record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    sys.stdout.write(json.dumps(record, ensure_ascii=False, default=str, sort_keys=True) + "\n")
    sys.stdout.flush()
