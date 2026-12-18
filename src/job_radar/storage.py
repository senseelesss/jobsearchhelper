import json
import hashlib
import sqlite3
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterable

from job_radar.db import PostgresConnection, database_target, postgres_ddl, split_statements
from job_radar.models import Job, semantic_key
from job_radar.screening import load_rules, screen_job

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    dedupe_key TEXT PRIMARY KEY,
    semantic_key TEXT NOT NULL,
    source TEXT NOT NULL,
    source_job_id TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT NOT NULL,
    snippet TEXT NOT NULL,
    url TEXT NOT NULL,
    email_message_id TEXT NOT NULL,
    email_received_at TEXT NOT NULL,
    alert_subject TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    screening_status TEXT NOT NULL DEFAULT 'review',
    rejection_reasons TEXT NOT NULL DEFAULT '[]',
    screening_rules_version TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    description_language TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL DEFAULT '',
    fetch_status TEXT NOT NULL DEFAULT '',
    fetch_error TEXT NOT NULL DEFAULT '',
    final_url TEXT NOT NULL DEFAULT '',
    description_hash TEXT NOT NULL DEFAULT '',
    description_confidence TEXT NOT NULL DEFAULT '',
    http_status INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS enrichment_cache (
    url TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    description_language TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL,
    fetch_status TEXT NOT NULL,
    fetch_error TEXT NOT NULL DEFAULT '',
    final_url TEXT NOT NULL DEFAULT '',
    description_hash TEXT NOT NULL DEFAULT '',
    description_confidence TEXT NOT NULL DEFAULT '',
    http_status INTEGER
);
CREATE TABLE IF NOT EXISTS application_packages (
    cache_key TEXT PRIMARY KEY,
    semantic_key TEXT NOT NULL,
    canonical_dedupe_key TEXT NOT NULL,
    candidate_profile_hash TEXT NOT NULL,
    description_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT NOT NULL,
    provisional INTEGER NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    response_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS job_scores (
    score_cache_key TEXT PRIMARY KEY,
    semantic_key TEXT NOT NULL,
    canonical_dedupe_key TEXT NOT NULL,
    candidate_profile_hash TEXT NOT NULL,
    description_hash TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT NOT NULL,
    provisional INTEGER NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    response_id TEXT NOT NULL DEFAULT '',
    score_status TEXT NOT NULL,
    score_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS application_drafts (
    draft_cache_key TEXT PRIMARY KEY,
    score_cache_key TEXT NOT NULL,
    semantic_key TEXT NOT NULL,
    canonical_dedupe_key TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    response_id TEXT NOT NULL DEFAULT '',
    draft_status TEXT NOT NULL,
    draft_error TEXT NOT NULL DEFAULT '',
    rewrite_attempted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS telegram_deliveries (
    semantic_key TEXT PRIMARY KEY,
    canonical_dedupe_key TEXT NOT NULL DEFAULT '',
    message_id INTEGER NOT NULL,
    delivered_at TEXT NOT NULL,
    delivery_status TEXT NOT NULL DEFAULT 'delivered',
    applied_at TEXT NOT NULL DEFAULT '',
    skipped_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'delivered',
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS telegram_state (
    state_key TEXT PRIMARY KEY,
    state_value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    days INTEGER NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    no_telegram INTEGER NOT NULL DEFAULT 0,
    counts_json TEXT NOT NULL DEFAULT '{}',
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS run_stage_history (
    run_id INTEGER NOT NULL,
    stage TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    item_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, stage),
    FOREIGN KEY (run_id) REFERENCES run_history(id)
);
CREATE TABLE IF NOT EXISTS run_item_status (
    run_id INTEGER NOT NULL,
    item_key TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, item_key, stage),
    FOREIGN KEY (run_id) REFERENCES run_history(id)
);
CREATE TABLE IF NOT EXISTS job_observations (
    dedupe_key TEXT NOT NULL,
    connector TEXT NOT NULL,
    search_url TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (dedupe_key, connector, search_url, content_hash)
);
CREATE TABLE IF NOT EXISTS applications (
    dedupe_key TEXT PRIMARY KEY,
    semantic_key TEXT NOT NULL,
    state TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS application_events (
    request_id TEXT PRIMARY KEY,
    dedupe_key TEXT NOT NULL,
    state TEXT NOT NULL,
    actor TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_outbox (
    notification_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    message_id INTEGER,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_seen (
    agent TEXT NOT NULL,
    item_id TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (agent, item_id)
);
CREATE TABLE IF NOT EXISTS app_config (
    config_key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS triage_results (
    triage_cache_key TEXT PRIMARY KEY,
    semantic_key TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    description_hash TEXT NOT NULL,
    profile_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    status TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    response_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_triage_results_description
ON triage_results(description_hash, prompt_version, created_at);
CREATE TABLE IF NOT EXISTS ai_spend_ledger (
    entry_id TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    operation TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_spend_ledger_day ON ai_spend_ledger(day);
CREATE TABLE IF NOT EXISTS schema_meta (
    meta_key TEXT PRIMARY KEY,
    meta_value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stage_leases (
    lock_name TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stage_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_window TEXT NOT NULL,
    stage TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_stage_runs_stage ON stage_runs(stage, id);
CREATE TABLE IF NOT EXISTS collect_progress (
    run_window TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    item_count INTEGER NOT NULL DEFAULT 0,
    inserted INTEGER NOT NULL DEFAULT 0,
    changed INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_window, source)
);
CREATE TABLE IF NOT EXISTS telegram_updates (
    update_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS health_signals (
    signal TEXT PRIMARY KEY,
    active INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_alert_items (
    chat_hash TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    semantic_key TEXT NOT NULL,
    notification_key TEXT NOT NULL,
    PRIMARY KEY (chat_hash, dedupe_key),
    FOREIGN KEY (notification_key) REFERENCES notification_outbox(notification_key)
);
"""

MIGRATION_COLUMNS = {
    "observed_at": "TEXT NOT NULL DEFAULT ''",
    "connector": "TEXT NOT NULL DEFAULT ''",
    "search_url": "TEXT NOT NULL DEFAULT ''",
    "published_at": "TEXT NOT NULL DEFAULT ''",
    "semantic_key": "TEXT NOT NULL DEFAULT ''",
    "screening_status": "TEXT NOT NULL DEFAULT 'review'",
    "rejection_reasons": "TEXT NOT NULL DEFAULT '[]'",
    "screening_rules_version": "TEXT NOT NULL DEFAULT ''",
    "description": "TEXT NOT NULL DEFAULT ''",
    "description_language": "TEXT NOT NULL DEFAULT ''",
    "fetched_at": "TEXT NOT NULL DEFAULT ''",
    "fetch_status": "TEXT NOT NULL DEFAULT ''",
    "fetch_error": "TEXT NOT NULL DEFAULT ''",
    "final_url": "TEXT NOT NULL DEFAULT ''",
    "description_hash": "TEXT NOT NULL DEFAULT ''",
    "description_confidence": "TEXT NOT NULL DEFAULT ''",
    "http_status": "INTEGER",
}

CACHE_MIGRATION_COLUMNS = {
    "description_confidence": "TEXT NOT NULL DEFAULT ''",
    "http_status": "INTEGER",
}

TELEGRAM_MIGRATION_COLUMNS = {
    "canonical_dedupe_key": "TEXT NOT NULL DEFAULT ''",
    "delivery_status": "TEXT NOT NULL DEFAULT 'delivered'",
    "applied_at": "TEXT NOT NULL DEFAULT ''",
    "skipped_at": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'delivered'",
    "error": "TEXT NOT NULL DEFAULT ''",
    "updated_at": "TEXT NOT NULL DEFAULT ''",
}


# Bump when _migrate() gains a new data fix that must run on existing databases.
MIGRATION_REVISION = 1


def _schema_version() -> str:
    """Fingerprint of the DDL and additive migrations; a new value forces setup."""
    material = json.dumps(
        [
            SCHEMA,
            MIGRATION_COLUMNS,
            CACHE_MIGRATION_COLUMNS,
            TELEGRAM_MIGRATION_COLUMNS,
            MIGRATION_REVISION,
        ],
        sort_keys=True,
    )
    return hashlib.sha256(material.encode()).hexdigest()[:16]


SCHEMA_VERSION = _schema_version()


@dataclass(frozen=True, slots=True)
class UpsertResult:
    inserted_keys: tuple[str, ...]
    changed_keys: tuple[str, ...]
    unchanged_keys: tuple[str, ...]
    affected_semantic_keys: tuple[str, ...]

    @property
    def inserted(self) -> int:
        return len(self.inserted_keys)

    @property
    def changed(self) -> int:
        return len(self.changed_keys)

    @property
    def unchanged(self) -> int:
        return len(self.unchanged_keys)


SOURCE_FIELDS = (
    "semantic_key",
    "title",
    "company",
    "location",
    "snippet",
    "url",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_database(target: str | Path) -> str | Path:
    """Map a configured target to a Postgres URL or a SQLite path (test hook)."""
    return database_target(target)


# Serializes concurrent schema creation/migration on a shared Postgres database.
SCHEMA_LOCK_ID = 7_202_612_181


def _timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (ValueError, TypeError):
            return datetime.min.replace(tzinfo=timezone.utc)
    return (
        parsed.replace(tzinfo=timezone.utc)
        if parsed.tzinfo is None
        else parsed.astimezone(timezone.utc)
    )


class JobRepository:
    def __init__(self, path: str | Path) -> None:
        target = resolve_database(path)
        self.target = target
        # True when this connection ran DDL/migrations (cold start on an old schema).
        self.schema_setup_ran = False
        if isinstance(target, str):
            self.dialect = "postgres"
            self.connection = PostgresConnection(target)
            # Serverless cold start: one cheap read skips DDL and migrations.
            if self._schema_current():
                return
            self.connection.execute("BEGIN")
            self.connection.execute("SELECT pg_advisory_xact_lock(?)", (SCHEMA_LOCK_ID,))
            if self._schema_current():  # Another instance finished setup meanwhile.
                self.connection.commit()
                return
            for statement in split_statements(postgres_ddl(SCHEMA)):
                self.connection.execute(statement)
            self._migrate()
            return
        self.dialect = "sqlite"
        path = target
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=5)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        if self._schema_current():
            return
        self.connection.executescript(SCHEMA)
        self._migrate()

    def _schema_current(self) -> bool:
        if self.is_postgres:
            exists = self.connection.execute(
                "SELECT to_regclass(?)", ("schema_meta",)
            ).fetchone()[0]
        else:
            exists = self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
            ).fetchone()
        if not exists:
            return False
        row = self.connection.execute(
            "SELECT meta_value FROM schema_meta WHERE meta_key = 'schema_version'"
        ).fetchone()
        return bool(row) and row[0] == SCHEMA_VERSION

    @property
    def is_postgres(self) -> bool:
        return self.dialect == "postgres"

    def _greatest(self, left: str, right: str) -> str:
        return f"{'GREATEST' if self.is_postgres else 'MAX'}({left}, {right})"

    def _columns(self, table: str) -> set[str]:
        if self.is_postgres:
            rows = self.connection.execute(
                """SELECT column_name AS name FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = ?""",
                (table,),
            )
        else:
            rows = self.connection.execute(f"PRAGMA table_info({table})")
        return {row["name"] for row in rows}

    def _add_missing_columns(self, table: str, columns: dict[str, str]) -> None:
        existing = self._columns(table)
        for name, definition in columns.items():
            if name not in existing:
                if self.is_postgres:
                    definition = postgres_ddl(definition)
                self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def __enter__(self) -> "JobRepository":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _migrate(self) -> None:
        self._add_missing_columns("jobs", MIGRATION_COLUMNS)
        self._add_missing_columns("enrichment_cache", CACHE_MIGRATION_COLUMNS)
        self._add_missing_columns("telegram_deliveries", TELEGRAM_MIGRATION_COLUMNS)
        self.connection.execute(
            """
            UPDATE telegram_deliveries
            SET delivery_status = CASE
                    WHEN status IN ('delivered', 'applied', 'skipped', 'failed')
                        THEN status
                    ELSE delivery_status
                END,
                status = CASE
                    WHEN status = 'failed' THEN 'failed'
                    WHEN delivery_status IN ('delivered', 'applied', 'skipped')
                        THEN delivery_status
                    ELSE status
                END
            """
        )
        for table in ("jobs", "enrichment_cache"):
            if self.is_postgres:
                self.connection.execute(
                    f"""
                    UPDATE {table}
                    SET http_status = CAST(substring(fetch_error from '^HTTP ([0-9]+)') AS INTEGER)
                    WHERE http_status IS NULL AND fetch_error ~ '^HTTP [0-9]'
                    """
                )
            else:
                self.connection.execute(
                    f"""
                    UPDATE {table}
                    SET http_status = CAST(substr(fetch_error, 6) AS INTEGER)
                    WHERE http_status IS NULL AND fetch_error GLOB 'HTTP [0-9]*'
                    """
                )
        self.connection.execute(
            """
            UPDATE jobs
            SET fetch_error = COALESCE(
                (
                    SELECT CASE enrichment_cache.fetch_status
                        WHEN 'expired' THEN 'expired listing'
                        WHEN 'blocked' THEN 'blocked page'
                        WHEN 'empty' THEN 'empty description'
                        WHEN 'failed' THEN 'fetch failed'
                        ELSE ''
                    END
                    FROM enrichment_cache
                    WHERE enrichment_cache.url = jobs.url
                ),
                ''
            )
            WHERE fetch_status = 'snippet_only' AND fetch_error = ''
            """
        )
        self.connection.execute(
            """
            UPDATE jobs
            SET http_status = 200
            WHERE http_status IS NULL
              AND fetch_status IN ('success', 'expired', 'empty')
            """
        )
        self.connection.execute(
            """
            UPDATE enrichment_cache
            SET http_status = 200
            WHERE http_status IS NULL
              AND fetch_status IN ('success', 'expired', 'empty')
            """
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_semantic_key ON jobs(semantic_key)"
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_jobs_screening_status ON jobs(screening_status)"
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_application_packages_semantic
            ON application_packages(semantic_key, created_at DESC)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_job_scores_semantic
            ON job_scores(semantic_key, created_at DESC)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_application_drafts_score
            ON application_drafts(score_cache_key, created_at DESC)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_run_item_status_item
            ON run_item_status(item_key, stage, updated_at DESC)
            """
        )
        rows = self.connection.execute(
            """
            SELECT dedupe_key, title, company, location
            FROM jobs
            WHERE semantic_key = ''
            """
        ).fetchall()
        for row in rows:
            self.connection.execute(
                "UPDATE jobs SET semantic_key = ? WHERE dedupe_key = ?",
                (
                    semantic_key(row["title"], row["company"], row["location"]),
                    row["dedupe_key"],
                ),
            )
        self._migrate_legacy_application_packages()
        self.connection.execute(
            """INSERT INTO schema_meta (meta_key, meta_value) VALUES ('schema_version', ?)
            ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value""",
            (SCHEMA_VERSION,),
        )
        self.schema_setup_ran = True
        self.connection.commit()

    def _migrate_legacy_application_packages(self) -> None:
        legacy_rows = self.connection.execute(
            "SELECT * FROM application_packages ORDER BY created_at"
        ).fetchall()
        for row in legacy_rows:
            exists = self.connection.execute(
                "SELECT 1 FROM job_scores WHERE score_cache_key = ?",
                (row["cache_key"],),
            ).fetchone()
            if exists:
                continue

            result: dict[str, Any] = {}
            if row["status"] == "success":
                try:
                    package = json.loads(row["result_json"])
                except json.JSONDecodeError:
                    package = {}
                score_fields = (
                    "match_score",
                    "score_confidence",
                    "recommendation",
                    "matching_strengths",
                    "missing_requirements",
                    "risk_flags",
                    "role_summary",
                )
                if all(field in package for field in score_fields):
                    result = {field: package[field] for field in score_fields}
                    result["provisional"] = bool(row["provisional"])

            score_status = "success" if result else "failed"
            score_error = "" if result else row["error"]
            self.connection.execute(
                """
                INSERT INTO job_scores (
                    score_cache_key, semantic_key, canonical_dedupe_key,
                    candidate_profile_hash, description_hash, prompt_version,
                    model, provisional, result_json, input_tokens, output_tokens,
                    total_tokens, estimated_cost_usd, response_id, score_status,
                    score_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["cache_key"],
                    row["semantic_key"],
                    row["canonical_dedupe_key"],
                    row["candidate_profile_hash"],
                    row["description_hash"],
                    row["prompt_version"],
                    row["model"],
                    row["provisional"],
                    json.dumps(result, ensure_ascii=False),
                    row["input_tokens"],
                    row["output_tokens"],
                    row["total_tokens"],
                    row["estimated_cost_usd"],
                    row["response_id"],
                    score_status,
                    score_error,
                    row["created_at"],
                ),
            )

            if score_status != "success":
                continue
            package = json.loads(row["result_json"])
            recommendation = result["recommendation"]
            if recommendation == "skip":
                draft_status = "not_applicable"
                draft_result: dict[str, Any] = {}
            else:
                draft_result = {
                    "cover_letter_language": package.get("cover_letter_language", "unknown"),
                    "cover_letter": package.get("cover_letter", ""),
                    "recruiter_message": package.get("recruiter_message", ""),
                }
                draft_status = "ready" if draft_result["cover_letter"] else "failed"
            self.connection.execute(
                """
                INSERT INTO application_drafts (
                    draft_cache_key, score_cache_key, semantic_key,
                    canonical_dedupe_key, prompt_version, model, result_json,
                    draft_status, draft_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(draft_cache_key) DO NOTHING
                """,
                (
                    f"legacy-{row['cache_key']}",
                    row["cache_key"],
                    row["semantic_key"],
                    row["canonical_dedupe_key"],
                    "legacy-package-v1",
                    row["model"],
                    json.dumps(draft_result, ensure_ascii=False),
                    draft_status,
                    "" if draft_status != "failed" else "Legacy draft was empty",
                    row["created_at"],
                ),
            )

    def classify(self, jobs: Iterable[Job]) -> UpsertResult:
        inserted: list[str] = []
        changed: list[str] = []
        unchanged: list[str] = []
        affected: set[str] = set()
        for job in self._merge_inputs(jobs):
            row = self.connection.execute(
                "SELECT * FROM jobs WHERE dedupe_key = ?", (job.dedupe_key,)
            ).fetchone()
            values = job.to_dict()
            if row is None:
                inserted.append(job.dedupe_key)
                affected.add(job.semantic_key)
            elif any(str(row[field]) != str(values[field]) for field in SOURCE_FIELDS):
                changed.append(job.dedupe_key)
                affected.update((str(row["semantic_key"]), job.semantic_key))
            else:
                unchanged.append(job.dedupe_key)
        return UpsertResult(
            tuple(inserted),
            tuple(changed),
            tuple(unchanged),
            tuple(sorted(affected)),
        )

    def upsert_detailed(self, jobs: Iterable[Job]) -> UpsertResult:
        items = self._merge_inputs(jobs)
        result = self.classify(items)
        mutable = set(result.inserted_keys) | set(result.changed_keys)
        observed_at = self._greatest("observed_at", ":observed_at")
        for job in items:
            values = job.to_dict()
            if job.dedupe_key not in mutable:
                self.connection.execute(
                    """
                    UPDATE jobs
                    SET email_message_id = :email_message_id,
                        email_received_at = :email_received_at,
                        alert_subject = :alert_subject,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE dedupe_key = :dedupe_key
                    """,
                    values,
                )
                self.connection.execute(
                    f"""UPDATE jobs SET observed_at = {observed_at},
                    connector = :connector, search_url = :search_url,
                    published_at = :published_at WHERE dedupe_key = :dedupe_key""",
                    values,
                )
                continue
            self.connection.execute(
                """
                INSERT INTO jobs (
                    dedupe_key, semantic_key, source, source_job_id, title, company, location,
                    snippet, url, email_message_id, email_received_at, alert_subject,
                    observed_at, connector, search_url, published_at
                ) VALUES (
                    :dedupe_key, :semantic_key, :source, :source_job_id, :title,
                    :company, :location,
                    :snippet, :url, :email_message_id, :email_received_at, :alert_subject,
                    :observed_at, :connector, :search_url, :published_at
                )
                ON CONFLICT(dedupe_key) DO UPDATE SET
                    semantic_key = excluded.semantic_key,
                    title = excluded.title,
                    company = excluded.company,
                    location = excluded.location,
                    snippet = excluded.snippet,
                    url = excluded.url,
                    email_message_id = excluded.email_message_id,
                    email_received_at = excluded.email_received_at,
                    alert_subject = excluded.alert_subject,
                    observed_at = excluded.observed_at,
                    connector = excluded.connector,
                    search_url = excluded.search_url,
                    published_at = excluded.published_at,
                    screening_status = 'review',
                    rejection_reasons = '[]',
                    screening_rules_version = '',
                    description = '',
                    description_language = '',
                    fetched_at = '',
                    fetch_status = '',
                    fetch_error = '',
                    final_url = '',
                    description_hash = '',
                    description_confidence = '',
                    http_status = NULL,
                    updated_at = CURRENT_TIMESTAMP
                """,
                values,
            )
        self.connection.commit()
        return result

    def _merge_inputs(self, jobs: Iterable[Job]) -> list[Job]:
        merged: dict[str, Job] = {}
        for job in jobs:
            row = merged.get(job.dedupe_key)
            if row is not None:
                previous = row.to_dict()
            else:
                stored = self.connection.execute(
                    "SELECT * FROM jobs WHERE dedupe_key = ?", (job.dedupe_key,)
                ).fetchone()
                previous = dict(stored) if stored else {}
            updates = {}
            for field in fields(Job):
                value = getattr(job, field.name)
                if not value and previous.get(field.name):
                    updates[field.name] = previous[field.name]
            if job.email_message_id and previous:
                newer_than_email = _timestamp(job.email_received_at) >= _timestamp(
                    previous.get("email_received_at", "")
                )
                newer_than_direct = previous.get("connector", "gmail") in {
                    "",
                    "gmail",
                } or _timestamp(job.email_received_at) >= _timestamp(
                    previous.get("observed_at", "")
                )
                if not newer_than_email or not newer_than_direct:
                    for key in ("title", "company", "location", "snippet", "url", "connector"):
                        if previous.get(key):
                            updates[key] = previous[key]
                if not newer_than_email:
                    for key in ("email_message_id", "email_received_at", "alert_subject"):
                        updates[key] = previous.get(key, "")
            merged[job.dedupe_key] = replace(job, **updates)
        return list(merged.values())

    def record_observation(self, job: Job) -> None:
        values = job.to_dict()
        payload = json.dumps({key: values[key] for key in SOURCE_FIELDS}, sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        now = job.observed_at or _now()
        last_seen = self._greatest("job_observations.last_seen_at", "excluded.last_seen_at")
        self.connection.execute(
            f"""INSERT INTO job_observations VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dedupe_key, connector, search_url, content_hash)
            DO UPDATE SET last_seen_at = {last_seen}""",
            (job.dedupe_key, job.connector or "gmail", job.search_url, digest, payload, now, now),
        )
        self.connection.commit()

    def set_application(
        self, key: str, state: str, request_id: str, actor="cli", note="", expected_revision=None
    ):
        with self.connection:
            if not self.connection.in_transaction:
                self.connection.execute("BEGIN IMMEDIATE")
            if self.is_postgres:
                self.connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (key,)
                )
            return self._set_application_locked(
                key, state, request_id, actor, note, expected_revision
            )

    def _set_application_locked(self, key, state, request_id, actor, note, expected_revision):
        states = {
            "not_applied",
            "saved",
            "applied",
            "interview",
            "offer",
            "rejected",
            "withdrawn",
            "skipped",
        }
        if state not in states:
            raise ValueError("Unsupported application state")
        replay = self.connection.execute(
            "SELECT dedupe_key, state FROM application_events WHERE request_id = ?", (request_id,)
        ).fetchone()
        if replay:
            if tuple(replay) != (key, state):
                raise ValueError("Request ID was already used for a different action")
            return "replay"
        job = self.connection.execute(
            "SELECT semantic_key FROM jobs WHERE dedupe_key = ?", (key,)
        ).fetchone()
        if not job:
            raise ValueError("Unknown vacancy ID")
        current = self.connection.execute(
            "SELECT revision FROM applications WHERE dedupe_key = ?", (key,)
        ).fetchone()
        revision = current[0] if current else 0
        if expected_revision is not None and expected_revision != revision:
            raise ValueError("Application revision conflict")
        with self.connection:
            self.connection.execute(
                "INSERT INTO application_events VALUES (?, ?, ?, ?, ?, ?)",
                (request_id, key, state, actor, note, _now()),
            )
            self.connection.execute(
                """INSERT INTO applications VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(dedupe_key) DO UPDATE SET state=excluded.state,
                revision=excluded.revision, updated_at=excluded.updated_at""",
                (key, job[0], state, revision + 1, _now()),
            )
        return "updated"

    def application_for(self, key: str) -> dict[str, Any]:
        row = self.connection.execute(
            """SELECT * FROM applications WHERE dedupe_key = ? OR semantic_key IN
            (SELECT semantic_key FROM jobs WHERE dedupe_key = ?)
            ORDER BY updated_at DESC LIMIT 1""",
            (key, key),
        ).fetchone()
        if row:
            return dict(row)
        # Preserve access to pre-ledger Applied/Skip actions.
        legacy = self.connection.execute(
            """SELECT delivery_status FROM telegram_deliveries WHERE semantic_key IN
            (SELECT semantic_key FROM jobs WHERE dedupe_key = ?)""",
            (key,),
        ).fetchone()
        return {
            "state": legacy[0] if legacy and legacy[0] in {"applied", "skipped"} else "not_applied",
            "revision": 0,
        }

    def upsert(self, jobs: Iterable[Job]) -> tuple[int, int]:
        result = self.upsert_detailed(jobs)
        return result.inserted, result.changed

    def screen_keys(self, dedupe_keys: Iterable[str]) -> dict[str, int]:
        keys = tuple(dict.fromkeys(dedupe_keys))
        counts = {"eligible": 0, "review": 0, "rejected": 0}
        if not keys:
            return counts
        placeholders = ",".join("?" for _ in keys)
        rows = self.connection.execute(
            f"""
            SELECT dedupe_key, title, company, location, snippet,
                   fetch_status, fetch_error, description, http_status
            FROM jobs WHERE dedupe_key IN ({placeholders})
            """,
            keys,
        ).fetchall()
        rules = load_rules()
        from job_radar.availability import is_expired

        for row in rows:
            result = screen_job(
                row["title"],
                row["location"],
                "\n".join(filter(None, (row["snippet"], row["description"]))),
                rules=rules,
                fetch_status="expired" if is_expired(dict(row)) else row["fetch_status"],
                fetch_error=row["fetch_error"],
            )
            self.connection.execute(
                """
                UPDATE jobs
                SET semantic_key = ?, screening_status = ?, rejection_reasons = ?,
                    screening_rules_version = ?, updated_at = CURRENT_TIMESTAMP
                WHERE dedupe_key = ?
                """,
                (
                    semantic_key(row["title"], row["company"], row["location"]),
                    result.status,
                    json.dumps(result.rejection_reasons, ensure_ascii=False),
                    result.rules_version,
                    row["dedupe_key"],
                ),
            )
            counts[result.status] += 1
        self.connection.commit()
        return counts

    def screen_all(self) -> dict[str, int]:
        keys = [row["dedupe_key"] for row in self.connection.execute("SELECT dedupe_key FROM jobs")]
        return self.screen_keys(keys)

    def all(
        self, only: str | None = None, require_description: bool = False
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM jobs"
        conditions: list[str] = []
        parameters: tuple[str, ...] = ()
        if only:
            conditions.append("screening_status = ?")
            parameters = (only,)
        if require_description:
            conditions.append("fetch_status IN ('success', 'snippet_only') AND description != ''")
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY email_received_at DESC, created_at DESC"
        rows = self.connection.execute(query, parameters).fetchall()
        results = [dict(row) for row in rows]
        for result in results:
            result["rejection_reasons"] = json.loads(result["rejection_reasons"])
        return results

    def cached_enrichment(self, url: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM enrichment_cache WHERE url = ?", (url,)
        ).fetchone()
        return dict(row) if row else None

    def cache_enrichment(self, url: str, values: dict[str, Any]) -> None:
        complete_values = {
            "description_confidence": "",
            "http_status": None,
            **values,
        }
        self.connection.execute(
            """
            INSERT INTO enrichment_cache (
                url, description, description_language, fetched_at, fetch_status,
                fetch_error, final_url, description_hash, description_confidence,
                http_status
            ) VALUES (
                :url, :description, :description_language, :fetched_at, :fetch_status,
                :fetch_error, :final_url, :description_hash, :description_confidence,
                :http_status
            )
            ON CONFLICT(url) DO UPDATE SET
                description = excluded.description,
                description_language = excluded.description_language,
                fetched_at = excluded.fetched_at,
                fetch_status = excluded.fetch_status,
                fetch_error = excluded.fetch_error,
                final_url = excluded.final_url,
                description_hash = excluded.description_hash,
                description_confidence = excluded.description_confidence,
                http_status = excluded.http_status
            """,
            {"url": url, **complete_values},
        )
        self.connection.commit()

    def update_enrichment(self, dedupe_key: str, values: dict[str, Any]) -> None:
        complete_values = {
            "description_confidence": "",
            "http_status": None,
            **values,
        }
        self.connection.execute(
            """
            UPDATE jobs
            SET description = :description,
                description_language = :description_language,
                fetched_at = :fetched_at,
                fetch_status = :fetch_status,
                fetch_error = :fetch_error,
                final_url = :final_url,
                description_hash = :description_hash,
                description_confidence = :description_confidence,
                http_status = :http_status,
                updated_at = CURRENT_TIMESTAMP
            WHERE dedupe_key = :dedupe_key
            """,
            {"dedupe_key": dedupe_key, **complete_values},
        )
        self.connection.commit()

    def cached_application_package(self, cache_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM application_packages WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        return dict(row) if row else None

    def save_application_package(self, values: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO application_packages (
                cache_key, semantic_key, canonical_dedupe_key,
                candidate_profile_hash, description_hash, prompt_version,
                model, provisional, result_json, input_tokens, output_tokens,
                total_tokens, estimated_cost_usd, response_id, status, error,
                created_at
            ) VALUES (
                :cache_key, :semantic_key, :canonical_dedupe_key,
                :candidate_profile_hash, :description_hash, :prompt_version,
                :model, :provisional, :result_json, :input_tokens, :output_tokens,
                :total_tokens, :estimated_cost_usd, :response_id, :status, :error,
                :created_at
            )
            ON CONFLICT(cache_key) DO UPDATE SET
                semantic_key = excluded.semantic_key,
                canonical_dedupe_key = excluded.canonical_dedupe_key,
                result_json = excluded.result_json,
                input_tokens = excluded.input_tokens,
                output_tokens = excluded.output_tokens,
                total_tokens = excluded.total_tokens,
                estimated_cost_usd = excluded.estimated_cost_usd,
                response_id = excluded.response_id,
                status = excluded.status,
                error = excluded.error,
                created_at = excluded.created_at,
                updated_at = CURRENT_TIMESTAMP
            """,
            values,
        )
        # Legacy packages are mirrored into scores/drafts at once; reconnects skip
        # migrations while the schema version is current.
        self._migrate_legacy_application_packages()
        self.connection.commit()

    def application_packages(self) -> list[dict[str, Any]]:
        match_score = (
            "(ranked.result_json::jsonb ->> 'match_score')::double precision DESC NULLS LAST"
            if self.is_postgres
            else "json_extract(ranked.result_json, '$.match_score') DESC"
        )
        rows = self.connection.execute(
            f"""
            WITH ranked AS (
                SELECT application_packages.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY semantic_key
                           ORDER BY created_at DESC, cache_key DESC
                       ) AS package_rank
                FROM application_packages
                WHERE status = 'success'
            )
            SELECT ranked.*, jobs.title, jobs.company, jobs.location,
                   jobs.url, jobs.final_url
            FROM ranked
            JOIN jobs ON jobs.dedupe_key = ranked.canonical_dedupe_key
            WHERE ranked.package_rank = 1
            ORDER BY {match_score},
                     ranked.created_at DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def cached_job_score(self, score_cache_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM job_scores WHERE score_cache_key = ?",
            (score_cache_key,),
        ).fetchone()
        return dict(row) if row else None

    def reusable_job_score(
        self,
        semantic_key: str,
        candidate_profile_hash: str,
        description_hash: str,
        prompt_version: str,
        model: str,
    ) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT * FROM job_scores
            WHERE semantic_key = ?
              AND candidate_profile_hash = ?
              AND description_hash = ?
              AND prompt_version = ?
              AND model = ?
              AND score_status = 'success'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (
                semantic_key,
                candidate_profile_hash,
                description_hash,
                prompt_version,
                model,
            ),
        ).fetchone()
        return dict(row) if row else None

    def failed_job_score(
        self,
        semantic_key: str,
        candidate_profile_hash: str,
        description_hash: str,
        prompt_version: str,
        model: str,
    ) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT * FROM job_scores
            WHERE semantic_key = ?
              AND candidate_profile_hash = ?
              AND description_hash = ?
              AND prompt_version = ?
              AND model = ?
              AND score_status = 'failed'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (
                semantic_key,
                candidate_profile_hash,
                description_hash,
                prompt_version,
                model,
            ),
        ).fetchone()
        return dict(row) if row else None

    def save_job_score(self, values: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO job_scores (
                score_cache_key, semantic_key, canonical_dedupe_key,
                candidate_profile_hash, description_hash, prompt_version,
                model, provisional, result_json, input_tokens, output_tokens,
                total_tokens, estimated_cost_usd, response_id, score_status,
                score_error, created_at
            ) VALUES (
                :score_cache_key, :semantic_key, :canonical_dedupe_key,
                :candidate_profile_hash, :description_hash, :prompt_version,
                :model, :provisional, :result_json, :input_tokens, :output_tokens,
                :total_tokens, :estimated_cost_usd, :response_id, :score_status,
                :score_error, :created_at
            )
            ON CONFLICT(score_cache_key) DO UPDATE SET
                canonical_dedupe_key = excluded.canonical_dedupe_key,
                result_json = excluded.result_json,
                input_tokens = excluded.input_tokens,
                output_tokens = excluded.output_tokens,
                total_tokens = excluded.total_tokens,
                estimated_cost_usd = excluded.estimated_cost_usd,
                response_id = excluded.response_id,
                score_status = excluded.score_status,
                score_error = excluded.score_error,
                created_at = excluded.created_at,
                updated_at = CURRENT_TIMESTAMP
            """,
            values,
        )
        self.connection.commit()

    def latest_job_scores(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            WITH ranked AS (
                SELECT job_scores.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY semantic_key
                           ORDER BY created_at DESC,
                             score_cache_key DESC
                       ) AS score_rank
                FROM job_scores
            )
            SELECT ranked.*, jobs.title, jobs.company, jobs.location,
                   jobs.url, jobs.final_url, jobs.screening_status,
                   jobs.fetch_status, jobs.fetch_error,
                   jobs.description_confidence, jobs.description_language,
                   jobs.description, jobs.description_hash, jobs.snippet,
                   jobs.email_received_at
            FROM ranked
            JOIN jobs ON jobs.dedupe_key = ranked.canonical_dedupe_key
            WHERE ranked.score_rank = 1
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def save_application_draft(self, values: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO application_drafts (
                draft_cache_key, score_cache_key, semantic_key,
                canonical_dedupe_key, prompt_version, model, result_json,
                input_tokens, output_tokens, total_tokens, estimated_cost_usd,
                response_id, draft_status, draft_error, rewrite_attempted,
                created_at
            ) VALUES (
                :draft_cache_key, :score_cache_key, :semantic_key,
                :canonical_dedupe_key, :prompt_version, :model, :result_json,
                :input_tokens, :output_tokens, :total_tokens, :estimated_cost_usd,
                :response_id, :draft_status, :draft_error, :rewrite_attempted,
                :created_at
            )
            ON CONFLICT(draft_cache_key) DO UPDATE SET
                result_json = excluded.result_json,
                input_tokens = excluded.input_tokens,
                output_tokens = excluded.output_tokens,
                total_tokens = excluded.total_tokens,
                estimated_cost_usd = excluded.estimated_cost_usd,
                response_id = excluded.response_id,
                draft_status = excluded.draft_status,
                draft_error = excluded.draft_error,
                rewrite_attempted = excluded.rewrite_attempted,
                created_at = excluded.created_at,
                updated_at = CURRENT_TIMESTAMP
            """,
            values,
        )
        self.connection.commit()

    def latest_application_draft(self, score_cache_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT * FROM application_drafts
            WHERE score_cache_key = ?
            ORDER BY
              CASE draft_status WHEN 'ready' THEN 0
                   WHEN 'not_applicable' THEN 1 ELSE 2 END,
              created_at DESC
            LIMIT 1
            """,
            (score_cache_key,),
        ).fetchone()
        return dict(row) if row else None

    def all_application_drafts(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM application_drafts ORDER BY created_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    def telegram_delivery(self, semantic_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM telegram_deliveries WHERE semantic_key = ?",
            (semantic_key,),
        ).fetchone()
        return dict(row) if row else None

    def save_telegram_delivery(
        self,
        semantic_key: str,
        message_id: int,
        delivered_at: str,
    ) -> None:
        score = self.connection.execute(
            """
            SELECT canonical_dedupe_key FROM job_scores
            WHERE semantic_key = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (semantic_key,),
        ).fetchone()
        canonical_dedupe_key = str(score["canonical_dedupe_key"]) if score else ""
        self.connection.execute(
            """
            INSERT INTO telegram_deliveries (
                semantic_key, canonical_dedupe_key, message_id, delivered_at,
                delivery_status, status, error
            ) VALUES (?, ?, ?, ?, 'delivered', 'delivered', '')
            ON CONFLICT(semantic_key) DO UPDATE SET
                canonical_dedupe_key = excluded.canonical_dedupe_key,
                message_id = excluded.message_id,
                delivered_at = excluded.delivered_at,
                delivery_status = 'delivered',
                status = 'delivered',
                error = '',
                applied_at = '',
                skipped_at = '',
                updated_at = CURRENT_TIMESTAMP
            """,
            (semantic_key, canonical_dedupe_key, message_id, delivered_at),
        )
        self.connection.commit()

    def update_telegram_status(
        self,
        semantic_key: str,
        status: str,
        timestamp: str,
    ) -> dict[str, Any] | None:
        delivery = self.telegram_delivery(semantic_key)
        if not delivery:
            return None
        if delivery["delivery_status"] == status:
            return delivery
        timestamp_column = "applied_at" if status == "applied" else "skipped_at"
        other_column = "skipped_at" if status == "applied" else "applied_at"
        self.connection.execute(
            f"""
            UPDATE telegram_deliveries
            SET delivery_status = ?,
                status = ?,
                {timestamp_column} = ?,
                {other_column} = '',
                updated_at = CURRENT_TIMESTAMP
            WHERE semantic_key = ?
            """,
            (status, status, timestamp, semantic_key),
        )
        self.connection.commit()
        return self.telegram_delivery(semantic_key)

    def telegram_state(self, key: str) -> str:
        row = self.connection.execute(
            "SELECT state_value FROM telegram_state WHERE state_key = ?",
            (key,),
        ).fetchone()
        return str(row["state_value"]) if row else ""

    def set_telegram_state(self, key: str, value: str) -> None:
        self.connection.execute(
            """
            INSERT INTO telegram_state (state_key, state_value)
            VALUES (?, ?)
            ON CONFLICT(state_key) DO UPDATE SET state_value = excluded.state_value
            """,
            (key, value),
        )
        self.connection.commit()

    def start_run(self, days: int, dry_run: bool, no_telegram: bool) -> int:
        cursor = self.connection.execute(
            """
            INSERT INTO run_history (
                started_at, status, days, dry_run, no_telegram
            ) VALUES (?, 'running', ?, ?, ?)
            """
            + (" RETURNING id" if self.is_postgres else ""),
            (_now(), days, int(dry_run), int(no_telegram)),
        )
        run_id = cursor.fetchone()[0] if self.is_postgres else cursor.lastrowid
        self.connection.commit()
        return int(run_id)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        counts: dict[str, int],
        estimated_cost_usd: float,
        error: str = "",
    ) -> None:
        self.connection.execute(
            """
            UPDATE run_history
            SET ended_at = ?, status = ?, counts_json = ?,
                estimated_cost_usd = ?, error = ?
            WHERE id = ?
            """,
            (
                _now(),
                status,
                json.dumps(counts, sort_keys=True),
                estimated_cost_usd,
                error,
                run_id,
            ),
        )
        self.connection.commit()

    def record_run_stage(
        self,
        run_id: int,
        stage: str,
        *,
        status: str,
        item_count: int = 0,
        error: str = "",
        started_at: str | None = None,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO run_stage_history (
                run_id, stage, started_at, ended_at, status, item_count, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, stage) DO UPDATE SET
                ended_at = excluded.ended_at,
                status = excluded.status,
                item_count = excluded.item_count,
                error = excluded.error
            """,
            (
                run_id,
                stage,
                started_at or _now(),
                _now(),
                status,
                item_count,
                error,
            ),
        )
        self.connection.commit()

    def record_run_item(
        self,
        run_id: int,
        item_key: str,
        stage: str,
        status: str,
        error: str = "",
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO run_item_status (
                run_id, item_key, stage, status, error, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id, item_key, stage) DO UPDATE SET
                status = excluded.status,
                error = excluded.error,
                updated_at = excluded.updated_at
            """,
            (run_id, item_key, stage, status, error, _now()),
        )
        self.connection.commit()

    def run_history(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.connection.execute("SELECT * FROM run_history ORDER BY id DESC")
        ]

    def interrupt_stale_runs(self) -> None:
        """Mark runs left 'running' by a stopped process; call only under the run lock."""
        self.connection.execute(
            "UPDATE run_history SET status='interrupted', ended_at=?, "
            "error='Previous process stopped before completion' WHERE status='running'",
            (_now(),),
        )
        self.connection.commit()

    # Notification outbox: reserve the immutable payload before any remote call.

    def reserve_notification(
        self,
        key: str,
        payload: str,
        alert_items: Iterable[tuple[str, str, str]] = (),
    ) -> bool:
        """Insert a pending notification once; record its daily items atomically.

        ``alert_items`` are ``(chat_hash, dedupe_key, semantic_key)`` tuples, stored
        only when this call created the notification. Returns whether it did.
        """
        with self.connection:
            inserted = self.connection.execute(
                """
                INSERT INTO notification_outbox (notification_key, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(notification_key) DO NOTHING
                """,
                (key, payload, _now()),
            ).rowcount
            if inserted:
                for chat_hash, dedupe_key, item_semantic_key in alert_items:
                    self.connection.execute(
                        """
                        INSERT INTO daily_alert_items VALUES (?, ?, ?, ?)
                        ON CONFLICT(chat_hash, dedupe_key) DO UPDATE SET
                            semantic_key = excluded.semantic_key,
                            notification_key = excluded.notification_key
                        """,
                        (chat_hash, dedupe_key, item_semantic_key, key),
                    )
        return bool(inserted)

    def notification(self, key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM notification_outbox WHERE notification_key=?", (key,)
        ).fetchone()
        return dict(row) if row else None

    def notification_delivered(self, key: str) -> bool:
        """True when the notification was sent or its send outcome is unknown."""
        return bool(
            self.connection.execute(
                "SELECT 1 FROM notification_outbox WHERE notification_key=? "
                "AND status IN ('sent','unknown')",
                (key,),
            ).fetchone()
        )

    def mark_notification_unknown(self, key: str) -> None:
        self.connection.execute(
            "UPDATE notification_outbox SET status='unknown', updated_at=? "
            "WHERE notification_key=?",
            (_now(), key),
        )
        self.connection.commit()

    def mark_notification_sent(self, key: str, message_id: int) -> None:
        self.connection.execute(
            "UPDATE notification_outbox SET status='sent', message_id=?, updated_at=? "
            "WHERE notification_key=?",
            (message_id, _now(), key),
        )
        self.connection.commit()

    def mark_notification_pending(self, key: str) -> None:
        """Return a rejected send to pending so a later run may retry it."""
        self.connection.execute(
            "UPDATE notification_outbox SET status='pending' WHERE notification_key=?", (key,)
        )
        self.connection.commit()

    def unknown_daily_notifications(self, chat_hash: str) -> int:
        return int(
            self.connection.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE notification_key LIKE ? "
                "AND status='unknown'",
                (f"daily:%:{chat_hash}",),
            ).fetchone()[0]
        )

    def daily_item_alerted(self, chat_hash: str, dedupe_key: str, item_semantic_key: str) -> bool:
        return bool(
            self.connection.execute(
                """SELECT 1 FROM daily_alert_items a JOIN notification_outbox n
                ON n.notification_key=a.notification_key
                WHERE a.chat_hash=? AND (a.dedupe_key=? OR a.semantic_key=?)
                AND n.status IN ('sent', 'unknown') LIMIT 1""",
                (chat_hash, dedupe_key, item_semantic_key),
            ).fetchone()
        )

    def delivered_daily_payloads(self, chat_hash: str) -> list[str]:
        """Payloads of sent/unknown daily digests (pre-item-ledger compatibility)."""
        return [
            str(row[0])
            for row in self.connection.execute(
                "SELECT payload FROM notification_outbox WHERE notification_key LIKE ? "
                "AND status IN ('sent', 'unknown')",
                (f"daily:%:{chat_hash}",),
            )
        ]

    # Agent bookkeeping.

    def agent_seen(self, agent: str, item_id: str) -> bool:
        return bool(
            self.connection.execute(
                "SELECT 1 FROM agent_seen WHERE agent=? AND item_id=?", (agent, item_id)
            ).fetchone()
        )

    def mark_agent_seen(self, agent: str, item_id: str, result: str = "") -> None:
        self.connection.execute(
            "INSERT INTO agent_seen VALUES (?, ?, ?, ?) "
            "ON CONFLICT(agent, item_id) DO NOTHING",
            (agent, item_id, result, _now()),
        )
        self.connection.commit()

    def agent_last_seen_at(self, agent: str) -> str | None:
        row = self.connection.execute(
            "SELECT MAX(created_at) FROM agent_seen WHERE agent=?", (agent,)
        ).fetchone()
        return row[0] if row else None

    def jobs_created_since(self, since: str) -> int:
        return int(
            self.connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE created_at >= ?", (since,)
            ).fetchone()[0]
        )

    def application_event_states_since(self, since: str) -> list[str]:
        return [
            str(row[0])
            for row in self.connection.execute(
                "SELECT state FROM application_events WHERE created_at >= ?", (since,)
            )
        ]

    def application_states(self) -> list[str]:
        return [str(row[0]) for row in self.connection.execute("SELECT state FROM applications")]

    # Private configuration (candidate profile, saved searches, company watchlist).

    def get_config(self, key: str) -> str | None:
        """Return the stored JSON text for ``key``, or None."""
        row = self.connection.execute(
            "SELECT value_json FROM app_config WHERE config_key = ?", (key,)
        ).fetchone()
        return str(row[0]) if row else None

    def config_value(self, key: str, default: Any = None) -> Any:
        stored = self.get_config(key)
        return default if stored is None else json.loads(stored)

    def set_config(self, key: str, value_json: str) -> None:
        json.loads(value_json)  # Reject invalid JSON before it is stored.
        self.connection.execute(
            """
            INSERT INTO app_config (config_key, value_json, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(config_key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, value_json, _now()),
        )
        self.connection.commit()

    def config_updated_at(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT updated_at FROM app_config WHERE config_key = ?", (key,)
        ).fetchone()
        return str(row[0]) if row else None

    # Backups.

    def table_names(self) -> list[str]:
        if self.is_postgres:
            query = """SELECT table_name FROM information_schema.tables
                WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'
                ORDER BY table_name"""
        else:
            query = """SELECT name FROM sqlite_master
                WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"""
        return [str(row[0]) for row in self.connection.execute(query)]

    def export_tables(self) -> dict[str, list[dict[str, Any]]]:
        """Every row of every table, for portable JSON backups."""
        return {
            table: [
                dict(row)
                for row in self.connection.execute(
                    'SELECT * FROM "' + table.replace('"', '""') + '"'
                )
            ]
            for table in self.table_names()
        }

    def stats(self) -> list[dict[str, str | int]]:
        rows = self.connection.execute(
            "SELECT source, COUNT(*) AS count FROM jobs GROUP BY source ORDER BY source"
        ).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        self.connection.close()

    # ------------------------------------------------------------------
    # M3/M4 agents: triage results and AI spend ledger (tables live in SCHEMA).
    # Portable SQL only (SQLite + Postgres); additive tables, no rewrites.
    # ------------------------------------------------------------------
    def triage_result(self, triage_cache_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM triage_results WHERE triage_cache_key = ?",
            (triage_cache_key,),
        ).fetchone()
        return dict(row) if row else None

    def save_triage_result(self, values: dict[str, Any]) -> None:
        """Insert or replace the outcome for one cache key; attempts accumulate."""
        self.connection.execute(
            """
            INSERT INTO triage_results (
                triage_cache_key, semantic_key, dedupe_key, description_hash,
                profile_hash, model, prompt_version, status, verdict, confidence,
                reason, result_json, input_tokens, output_tokens, total_tokens,
                estimated_cost_usd, response_id, error, attempts, created_at, updated_at
            ) VALUES (
                :triage_cache_key, :semantic_key, :dedupe_key, :description_hash,
                :profile_hash, :model, :prompt_version, :status, :verdict, :confidence,
                :reason, :result_json, :input_tokens, :output_tokens, :total_tokens,
                :estimated_cost_usd, :response_id, :error, 1, :created_at, :created_at
            )
            ON CONFLICT(triage_cache_key) DO UPDATE SET
                semantic_key = excluded.semantic_key,
                dedupe_key = excluded.dedupe_key,
                status = excluded.status,
                verdict = excluded.verdict,
                confidence = excluded.confidence,
                reason = excluded.reason,
                result_json = excluded.result_json,
                input_tokens = excluded.input_tokens,
                output_tokens = excluded.output_tokens,
                total_tokens = excluded.total_tokens,
                estimated_cost_usd = excluded.estimated_cost_usd,
                response_id = excluded.response_id,
                error = excluded.error,
                attempts = triage_results.attempts + 1,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            values,
        )
        self.connection.commit()

    def latest_triage_by_description(self, prompt_version: str) -> dict[str, dict[str, Any]]:
        """Newest successful triage per description hash for one prompt version."""
        rows = self.connection.execute(
            """
            SELECT * FROM triage_results
            WHERE status = 'success' AND prompt_version = ?
            ORDER BY created_at DESC, triage_cache_key DESC
            """,
            (prompt_version,),
        ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            latest.setdefault(row["description_hash"], dict(row))
        return latest

    def triage_results(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM triage_results ORDER BY created_at DESC, triage_cache_key DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    def record_ai_spend(self, values: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO ai_spend_ledger (
                entry_id, day, operation, model, input_tokens, output_tokens,
                estimated_cost_usd, created_at
            ) VALUES (
                :entry_id, :day, :operation, :model, :input_tokens, :output_tokens,
                :estimated_cost_usd, :created_at
            )
            ON CONFLICT(entry_id) DO NOTHING
            """,
            values,
        )
        self.connection.commit()

    def ai_spend_for_day(self, day: str) -> float:
        row = self.connection.execute(
            "SELECT COALESCE(SUM(estimated_cost_usd), 0) FROM ai_spend_ledger WHERE day = ?",
            (day,),
        ).fetchone()
        return float(row[0] or 0)

    # ---------------------- end of M3/M4 agent block -------------------

    # ------------------------------------------------------------------
    # M5/M6 serverless operation: leases, stage runs, collection progress,
    # webhook idempotency and health signals. Portable SQL only.
    # ------------------------------------------------------------------
    def acquire_lease(self, name: str, owner: str, ttl_seconds: float) -> bool:
        """Take ``name`` for ``owner`` unless another live owner holds it.

        One statement decides atomically on both backends: an expired lease is
        overwritten, a live one is left untouched (rowcount 0).
        """
        now = datetime.now(timezone.utc)
        expires = datetime.fromtimestamp(now.timestamp() + ttl_seconds, timezone.utc)
        with self.connection:
            changed = self.connection.execute(
                """
                INSERT INTO stage_leases (lock_name, owner, acquired_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(lock_name) DO UPDATE SET
                    owner = excluded.owner,
                    acquired_at = excluded.acquired_at,
                    expires_at = excluded.expires_at
                WHERE stage_leases.expires_at < excluded.acquired_at
                """,
                (name, owner, now.isoformat(), expires.isoformat()),
            ).rowcount
        return bool(changed)

    def release_lease(self, name: str, owner: str) -> None:
        with self.connection:
            self.connection.execute(
                "DELETE FROM stage_leases WHERE lock_name = ? AND owner = ?", (name, owner)
            )

    def lease(self, name: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM stage_leases WHERE lock_name = ?", (name,)
        ).fetchone()
        return dict(row) if row else None

    def start_stage_run(self, run_window: str, stage: str) -> int:
        cursor = self.connection.execute(
            "INSERT INTO stage_runs (run_window, stage, started_at, status) "
            "VALUES (?, ?, ?, 'running')" + (" RETURNING id" if self.is_postgres else ""),
            (run_window, stage, _now()),
        )
        run_id = cursor.fetchone()[0] if self.is_postgres else cursor.lastrowid
        self.connection.commit()
        return int(run_id)

    def finish_stage_run(
        self, run_id: int, status: str, detail: dict[str, Any], error: str = ""
    ) -> None:
        self.connection.execute(
            "UPDATE stage_runs SET ended_at = ?, status = ?, detail_json = ?, error = ? "
            "WHERE id = ?",
            (_now(), status, json.dumps(detail, sort_keys=True, default=str), error[:2000],
             run_id),
        )
        self.connection.commit()

    def interrupt_stale_stage_runs(self, stage_names: Iterable[str], started_before: str) -> int:
        names = tuple(stage_names)
        if not names:
            return 0
        placeholders = ",".join("?" for _ in names)
        count = self.connection.execute(
            f"""UPDATE stage_runs SET status = 'interrupted', ended_at = ?,
            error = 'Previous invocation stopped before completion'
            WHERE status = 'running' AND started_at < ? AND stage IN ({placeholders})""",
            (_now(), started_before, *names),
        ).rowcount
        self.connection.commit()
        return int(count or 0)

    def stage_runs(self, limit: int = 50, stage: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM stage_runs"
        parameters: tuple[Any, ...] = ()
        if stage:
            query += " WHERE stage = ?"
            parameters = (stage,)
        query += " ORDER BY id DESC LIMIT ?"
        rows = self.connection.execute(query, (*parameters, int(limit))).fetchall()
        return [dict(row) for row in rows]

    def earliest_stage_run_at(self) -> str | None:
        row = self.connection.execute("SELECT MIN(started_at) FROM stage_runs").fetchone()
        return str(row[0]) if row and row[0] else None

    def stage_names(self) -> list[str]:
        return [
            str(row[0])
            for row in self.connection.execute("SELECT DISTINCT stage FROM stage_runs")
        ]

    def last_stage_run(
        self, stage: str, statuses: Iterable[str], run_window: str | None = None
    ) -> dict[str, Any] | None:
        names = tuple(statuses)
        placeholders = ",".join("?" for _ in names)
        query = f"SELECT * FROM stage_runs WHERE stage = ? AND status IN ({placeholders})"
        parameters: tuple[Any, ...] = (stage, *names)
        if run_window is not None:
            query += " AND run_window = ?"
            parameters += (run_window,)
        row = self.connection.execute(query + " ORDER BY id DESC LIMIT 1", parameters).fetchone()
        return dict(row) if row else None

    def collect_progress(self, run_window: str) -> dict[str, dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM collect_progress WHERE run_window = ? ORDER BY source",
            (run_window,),
        ).fetchall()
        return {str(row["source"]): dict(row) for row in rows}

    def record_collect_progress(
        self,
        run_window: str,
        source: str,
        *,
        status: str,
        item_count: int = 0,
        inserted: int = 0,
        changed: int = 0,
        error: str = "",
    ) -> None:
        """Upsert one source's outcome for the window; attempts accumulate."""
        self.connection.execute(
            """
            INSERT INTO collect_progress (
                run_window, source, status, attempts, item_count, inserted, changed,
                error, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
            ON CONFLICT(run_window, source) DO UPDATE SET
                status = excluded.status,
                attempts = collect_progress.attempts + 1,
                item_count = excluded.item_count,
                inserted = collect_progress.inserted + excluded.inserted,
                changed = collect_progress.changed + excluded.changed,
                error = excluded.error,
                updated_at = excluded.updated_at
            """,
            (run_window, source, status, item_count, inserted, changed, error[:500], _now()),
        )
        self.connection.commit()

    def claim_telegram_update(self, update_id: int, kind: str) -> str:
        """Return 'new' for a first delivery, else the stored status ('done'/'processing')."""
        now = _now()
        with self.connection:
            inserted = self.connection.execute(
                """INSERT INTO telegram_updates (update_id, kind, status, received_at, updated_at)
                VALUES (?, ?, 'processing', ?, ?) ON CONFLICT(update_id) DO NOTHING""",
                (int(update_id), kind, now, now),
            ).rowcount
        if inserted:
            return "new"
        row = self.connection.execute(
            "SELECT status FROM telegram_updates WHERE update_id = ?", (int(update_id),)
        ).fetchone()
        return str(row[0]) if row else "new"

    def finish_telegram_update(self, update_id: int, status: str) -> None:
        self.connection.execute(
            "UPDATE telegram_updates SET status = ?, updated_at = ? WHERE update_id = ?",
            (status, _now(), int(update_id)),
        )
        self.connection.commit()

    def set_health_signal(self, signal: str, active: bool, detail: str = "") -> None:
        self.connection.execute(
            """INSERT INTO health_signals (signal, active, detail, updated_at)
            VALUES (?, ?, ?, ?) ON CONFLICT(signal) DO UPDATE SET
            active = excluded.active, detail = excluded.detail,
            updated_at = excluded.updated_at""",
            (signal, int(active), detail[:300], _now()),
        )
        self.connection.commit()

    def health_signals(self) -> dict[str, dict[str, Any]]:
        return {
            str(row["signal"]): dict(row)
            for row in self.connection.execute("SELECT * FROM health_signals")
        }

    def unknown_notification_count(self) -> int:
        return int(
            self.connection.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE status = 'unknown'"
            ).fetchone()[0]
        )

    def dedupe_keys(self) -> list[str]:
        return [str(row[0]) for row in self.connection.execute("SELECT dedupe_key FROM jobs")]

    def prune_operational(self, before: str) -> dict[str, int]:
        """Drop old webhook/progress/stage bookkeeping; never touches vacancies or ledger."""
        counts = {}
        with self.connection:
            for table, column in (
                ("telegram_updates", "received_at"),
                ("collect_progress", "updated_at"),
                ("stage_runs", "started_at"),
            ):
                counts[table] = int(
                    self.connection.execute(
                        f"DELETE FROM {table} WHERE {column} < ?", (before,)
                    ).rowcount
                    or 0
                )
        return counts
