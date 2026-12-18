import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def backup_database(source: Path | str, directory: Path, keep: int = 7) -> Path:
    from job_radar import storage

    resolved = storage.resolve_database(source)
    if isinstance(resolved, str):
        return _export_json(resolved, directory, keep)
    source = resolved
    if not source.is_file():
        raise ValueError("Database does not exist")
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / f"job-radar-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}.db"
    with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(output) as target:
            original.backup(target)
            if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup integrity check failed")
    for old in sorted(directory.glob("job-radar-*.db"))[: -max(1, keep)]:
        old.unlink()
    return output


def _export_json(url: str, directory: Path, keep: int) -> Path:
    """Postgres backup: a JSON document with every row of every table.

    Point-in-time recovery stays the provider's job (e.g. Neon); this export is a
    portable, inspectable copy written atomically next to earlier ones.
    """
    from job_radar.storage import JobRepository

    directory.mkdir(parents=True, exist_ok=True)
    created_at = datetime.now(timezone.utc)
    with JobRepository(url) as repository:
        tables = repository.export_tables()
    document = {
        "format": "job-radar-json-backup",
        "version": 1,
        "created_at": created_at.isoformat(),
        "tables": tables,
    }
    output = directory / f"job-radar-{created_at.strftime('%Y%m%dT%H%M%S%f')}.json"
    temporary = output.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(document, ensure_ascii=False, default=str))
    json.loads(temporary.read_text())
    temporary.replace(output)
    for old in sorted(directory.glob("job-radar-*.json"))[: -max(1, keep)]:
        old.unlink()
    return output
