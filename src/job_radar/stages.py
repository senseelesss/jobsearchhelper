"""Resumable, idempotent pipeline stages for serverless operation (M5/M6).

Each stage is safe to repeat and ends inside one function invocation: it stops
starting new work once its time budget (default 240 s of the 300 s limit) is
spent. Progress lives in the database, so a later invocation continues where the
previous one stopped and an invocation after completion is a cheap no-op.

Stages: ``collect`` (Gmail + saved searches + ATS boards, per-window progress),
``screen`` (rules + optional AI triage), ``score``, ``crew`` (writer/inbox/coach/
scout), ``digest`` (one Telegram digest per window) and ``maintenance`` (health
alerts, opt-in weekly Telegram backup, pruning).

A *window* is one collection round: the Vienna date for the morning round and
``<date>-pm`` after 14:00 for the optional evening round.
"""

import gzip
import hashlib
import json
import os
import time
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from job_radar.config import Settings
from job_radar.errors import error_label
from job_radar.locks import PIPELINE_LOCK, STAGE_LEASE_SECONDS, RunAlreadyActiveError, pipeline_lock
from job_radar.logs import log_event
from job_radar.storage import JobRepository

STAGES = ("collect", "screen", "score", "crew", "digest", "maintenance")
PIPELINE_STAGES = tuple(stage for stage in STAGES if stage != "maintenance")
VIENNA = ZoneInfo("Europe/Vienna")
EVENING_HOUR = 14
# Outcomes after which a source is not retried in the same window.
SOURCE_DONE = {"success", "empty", "partial"}
# Seconds a source needs before the deadline to be started at all.
SOURCE_RESERVE = {"gmail": 45, "search": 60, "board": 25}
ALERT_SENDERS_QUERY = (
    "(from:jobalerts-noreply@linkedin.com OR from:donotreply@jobalert.indeed.com)"
)


def run_window(now: datetime) -> str:
    local = now.astimezone(VIENNA)
    day = local.date().isoformat()
    return f"{day}-pm" if local.hour >= EVENING_HOUR else day


def vienna_day(now: datetime) -> str:
    return now.astimezone(VIENNA).date().isoformat()


def _env_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True, slots=True)
class StageOptions:
    """Tunables for serverless stages; every field maps to ``JOB_RADAR_<NAME>``."""

    budget_seconds: float = 240
    search_pages: int = 2
    search_limit: int = 25
    search_details: int = 3
    email_limit: int = 100
    email_days: int = 3
    max_source_attempts: int = 2
    triage_limit: int = 0
    triage_max_cost: float = 0.05
    score_limit: int = 0
    writer_limit: int = 3
    writer_min_score: int = 60
    inbox: bool = True
    inbox_days: int = 3
    inbox_limit: int = 50
    coach_auto_add: bool = False
    scout_auto_add: bool = False
    scout_max_new: int = 5
    # Opt-in (JOB_RADAR_TELEGRAM_BACKUP=true): the document holds the private profile
    # and the full database. Neon point-in-time recovery is the primary backup.
    telegram_backup: bool = False
    evening_digest: bool = True
    searches_file: str = "data/searches.yaml"
    companies_file: str = "data/companies.yaml"

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "StageOptions":
        environ = os.environ if environ is None else environ
        values: dict[str, Any] = {}
        for item in fields(cls):
            raw = environ.get(f"JOB_RADAR_{item.name.upper()}")
            if raw is None or not raw.strip():
                continue
            kind = type(item.default)
            values[item.name] = _env_bool(raw) if kind is bool else kind(raw.strip())
        options = cls(**values)
        if not 30 <= options.budget_seconds <= 280:
            raise ValueError("JOB_RADAR_BUDGET_SECONDS must be within 30..280")
        return options


@dataclass(slots=True)
class StageDeps:
    """Everything a stage touches outside the database; tests pass fakes."""

    database: Path | str
    settings: Settings
    options: StageOptions = field(default_factory=StageOptions)
    output: Path = Path("outputs/daily")
    telegram: Any = None
    chat_id: str = ""
    # (limit) -> email messages with job alerts; None when Gmail is not configured.
    fetch_emails: Callable[[int], Iterable[Any]] | None = None
    # () -> recent employer replies for the inbox agent.
    fetch_replies: Callable[[], Iterable[Any]] | None = None
    # (SavedSearch | BoardSource, max_seconds) -> CollectionBatch.
    collect: Callable[[Any, float], Any] | None = None
    # () -> AI provider or None; may raise for broken configuration.
    provider_factory: Callable[[], Any] | None = None
    board_verifier_factory: Callable[[], Any] | None = None
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
    clock: Callable[[], float] = time.monotonic


@dataclass(slots=True)
class StageContext:
    repository: JobRepository
    deps: StageDeps
    window: str
    day: str
    deadline: float

    @property
    def options(self) -> StageOptions:
        return self.deps.options

    def remaining(self) -> float:
        return self.deadline - self.deps.clock()


# ---------------------------------------------------------------- helpers


def _profile(ctx: StageContext) -> dict | None:
    from job_radar.candidate import load_candidate_profile

    try:
        return load_candidate_profile(ctx.deps.settings.candidate_profile_path, ctx.repository)
    except (FileNotFoundError, ValueError):
        return None


def _provider(ctx: StageContext, errors: list[str]):
    """Budgeted, deadline-guarded provider, or None (no paid calls)."""
    from job_radar.ai.budget import budgeted, with_deadline

    if ctx.deps.provider_factory is None:
        return None
    try:
        provider = ctx.deps.provider_factory()
    except Exception as error:
        errors.append(f"AI configuration: {error_label(error)}")
        return None
    if provider is None:
        return None
    settings = ctx.deps.settings
    provider = budgeted(
        provider, ctx.repository, settings.ai_daily_budget_usd,
        settings.openai_input_cost_per_million, settings.openai_output_cost_per_million,
    )
    return with_deadline(provider, ctx.deadline, ctx.deps.clock)


def _local_or_none(path: str) -> Path | None:
    """The agent-edited config file when present, else None (database copy)."""
    candidate = Path(path)
    return candidate if candidate.exists() else None


def _searches(ctx: StageContext, errors: list[str]):
    from job_radar.searches import load_searches

    try:
        return load_searches(Path(ctx.options.searches_file), ctx.repository)
    except Exception as error:
        errors.append(f"Search configuration: {error_label(error)}")
        return []


def _boards(ctx: StageContext, errors: list[str]):
    from job_radar.companies import board_sources, load_companies

    path = Path(ctx.options.companies_file)
    try:
        if not path.exists() and ctx.repository.get_config("companies") is None:
            return []
        return board_sources(load_companies(path, repository=ctx.repository))
    except Exception as error:
        errors.append(f"Company configuration: {error_label(error)}")
        return []


def _budget_exhausted(ctx: StageContext) -> bool:
    budget = ctx.deps.settings.ai_daily_budget_usd
    return budget is not None and ctx.repository.ai_spend_for_day(ctx.day) >= budget


# ---------------------------------------------------------------- stages


def stage_collect(ctx: StageContext) -> dict:
    from job_radar.daily import collect_emails, collect_source
    from job_radar.health import GMAIL_SIGNAL

    repository, deps, options = ctx.repository, ctx.deps, ctx.options
    errors: list[str] = []
    sources: list[tuple[str, str, Any]] = []
    if deps.fetch_emails is not None:
        sources.append(("gmail", "gmail", None))
    if deps.collect is not None:
        sources += [(search.name, "search", search) for search in _searches(ctx, errors)]
        sources += [(board.name, "board", board) for board in _boards(ctx, errors)]
    if not sources:
        errors.append("No sources configured; run config-push or set GMAIL_TOKEN_JSON")
        return {"status": "failed", "errors": errors, "sources_total": 0, "complete": False}
    progress = repository.collect_progress(ctx.window)

    def done(name: str) -> bool:
        row = progress.get(name)
        return bool(row) and (
            row["status"] in SOURCE_DONE or row["attempts"] >= options.max_source_attempts
        )

    # Never-attempted sources first, then retries; Gmail before searches before boards.
    order = {"gmail": 0, "search": 1, "board": 2}
    pending = sorted(
        (source for source in sources if not done(source[0])),
        key=lambda source: (source[0] in progress, order[source[1]]),
    )
    if not pending:
        return {
            "status": "noop", "complete": True, "sources_total": len(sources),
            "attempted": 0, "errors": errors,
        }
    attempted: list[dict] = []
    deferred = 0
    for index, (name, kind, payload) in enumerate(pending):
        remaining = ctx.remaining()
        if remaining < SOURCE_RESERVE[kind]:
            deferred = len(pending) - index
            break
        if kind == "gmail":
            outcome = collect_emails(
                repository,
                lambda: deps.fetch_emails(options.email_limit),
                budget_seconds=max(10.0, min(120.0, remaining - 35)),
                clock=deps.clock,
            )
            fetch_failed = any(error.startswith("Email:") for error in outcome["errors"])
            status = (
                "failed" if fetch_failed
                else "deferred" if outcome["budget_stopped"]
                else "partial" if outcome["errors"]
                else "success"
            )
            repository.set_health_signal(
                GMAIL_SIGNAL, outcome["invalid_grant"],
                "reauthorize Gmail" if outcome["invalid_grant"] else "",
            )
            result = {
                "name": "gmail", "status": status, "jobs": outcome["emails"],
                "inserted": outcome["inserted"], "changed": outcome["changed"],
                "error": "; ".join(outcome["errors"])[:300],
            }
        else:
            max_seconds = max(10.0, remaining - 45)
            result = collect_source(
                repository, payload,
                lambda _url, source=payload, seconds=max_seconds: deps.collect(source, seconds),
            )
        repository.record_collect_progress(
            ctx.window, name, status=result["status"], item_count=result["jobs"],
            inserted=result["inserted"], changed=result["changed"], error=result["error"],
        )
        attempted.append(
            {key: result[key] for key in ("name", "status", "jobs", "inserted")}
        )
        if result["error"]:
            errors.append(result["error"])
    progress = repository.collect_progress(ctx.window)
    remaining_sources = sum(not done(source[0]) for source in sources)
    succeeded = [item for item in attempted if item["status"] in SOURCE_DONE]
    if attempted and not succeeded:
        status = "failed"
    elif errors or deferred or len(succeeded) < len(attempted):
        status = "partial"
    else:
        status = "success"
    return {
        "status": status,
        "complete": remaining_sources == 0,
        "sources_total": len(sources),
        "attempted": len(attempted),
        "deferred": deferred,
        "remaining": remaining_sources,
        "inserted": sum(item["inserted"] for item in attempted),
        "results": attempted,
        "errors": errors[:20],
    }


def stage_screen(ctx: StageContext) -> dict:
    from job_radar.daily import rescreen

    errors: list[str] = []
    counts = rescreen(ctx.repository)
    result: dict[str, Any] = {"screening": counts, "triage": {"status": "disabled"}}
    if ctx.options.triage_limit:
        from job_radar.agents.triage import run_triage

        provider = _provider(ctx, errors)
        if provider is None:
            result["triage"] = {"status": "unavailable"}
            errors.append("Triage unavailable; check OPENAI_API_KEY")
        else:
            settings = ctx.deps.settings
            summary = run_triage(
                ctx.repository, provider, _profile(ctx) or {},
                limit=ctx.options.triage_limit, max_cost_usd=ctx.options.triage_max_cost,
                input_cost_per_million=settings.openai_input_cost_per_million,
                output_cost_per_million=settings.openai_output_cost_per_million,
            )
            result["triage"] = {
                "status": summary.status, "triaged": summary.triaged,
                "cached": summary.cached, "failed": summary.failed,
                "budget_stopped": summary.budget_stopped,
                "estimated_cost_usd": summary.estimated_cost_usd,
            }
            errors.extend(f"Triage: {error}" for error in dict.fromkeys(summary.errors))
    result["errors"] = errors[:20]
    result["budget_exhausted"] = _budget_exhausted(ctx)
    result["status"] = "partial" if errors else "success"
    return result


def stage_score(ctx: StageContext) -> dict:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.daily import _reviewable, review_rows
    from job_radar.matching import score_jobs

    limit = ctx.options.score_limit
    if not limit:
        return {"status": "skipped", "reason": "JOB_RADAR_SCORE_LIMIT is 0", "requested": False}
    errors: list[str] = []
    profile = _profile(ctx)
    if not profile or not any(profile.get(key) for key in ("experience", "projects", "education")):
        return {"status": "failed", "errors": ["Scoring needs a filled candidate profile"],
                "requested": True}
    provider = _provider(ctx, errors)
    if provider is None:
        return {"status": "failed", "errors": errors or ["Scoring unavailable; no AI provider"],
                "requested": True}
    rows = review_rows(ctx.repository, candidate_profile_hash(profile), provider.model)
    keys = {
        row["semantic_key"]
        for row in rows
        if _reviewable(row) and row["effective_status"] == "eligible"
    }
    settings = ctx.deps.settings
    summary = score_jobs(
        ctx.repository, provider, profile, only=None, limit=limit,
        semantic_keys=keys, retry_after_seconds=86400,
        input_cost_per_million=settings.openai_input_cost_per_million,
        output_cost_per_million=settings.openai_output_cost_per_million,
    )
    errors.extend(f"Scoring: {error}" for error in summary.errors)
    return {
        "status": "partial" if summary.failed or errors else "success",
        "requested": True,
        "eligible": len(keys),
        "scored": summary.scored, "cached": summary.cached,
        "failed": summary.failed, "skipped": summary.skipped,
        "estimated_cost_usd": summary.estimated_cost_usd,
        "budget_exhausted": _budget_exhausted(ctx),
        "errors": errors[:20],
    }


def stage_crew(ctx: StageContext) -> dict:
    from job_radar.agents.crew import crew_agents

    errors: list[str] = []
    profile = _profile(ctx)
    provider = _provider(ctx, errors) if profile else None
    verifier = None
    if provider is not None and ctx.deps.board_verifier_factory is not None:
        verifier = ctx.deps.board_verifier_factory()
    settings, options = ctx.deps.settings, ctx.options
    report = crew_agents(
        ctx.repository, provider=provider, profile=profile, telegram=ctx.deps.telegram,
        chat_id=ctx.deps.chat_id,
        fetch_replies=ctx.deps.fetch_replies if options.inbox else None,
        searches_path=_local_or_none(options.searches_file),
        companies_path=_local_or_none(options.companies_file),
        writer_limit=options.writer_limit, writer_min_score=options.writer_min_score,
        inbox_limit=options.inbox_limit, coach_auto_add=options.coach_auto_add,
        verify_board=verifier, scout_auto_add=options.scout_auto_add,
        scout_max_new=options.scout_max_new, ai_daily_budget_usd=settings.ai_daily_budget_usd,
        input_cost_per_million=settings.openai_input_cost_per_million,
        output_cost_per_million=settings.openai_output_cost_per_million,
        deadline=ctx.deadline, clock=ctx.deps.clock,
    )
    errors += report["errors"]
    if any("invalid_grant" in error for error in errors):
        from job_radar.health import GMAIL_SIGNAL

        ctx.repository.set_health_signal(GMAIL_SIGNAL, True, "reauthorize Gmail")
    summary = {
        agent: (value if isinstance(value, str) else {
            key: item for key, item in value.items() if isinstance(item, (int, float, bool))
        })
        for agent, value in report.items()
        if agent in {"writer", "inbox", "coach", "scout"}
    }
    return {
        "status": "partial" if errors else "success",
        "agents": summary,
        "budget_exhausted": _budget_exhausted(ctx),
        "errors": errors[:20],
    }


def _export_line(ctx: StageContext) -> list[str]:
    from job_radar.signing import export_link, signing_key

    settings = ctx.deps.settings
    key = signing_key(settings.export_signing_key, settings.cron_secret)
    if not settings.public_base_url or key is None:
        return []
    link = export_link(settings.public_base_url, key, ctx.deps.now().timestamp())
    return [f"Excel (7 days): {link}"]


def stage_digest(ctx: StageContext) -> dict:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.daily import _deliver, review_rows, shortlist_rows
    from job_radar.health import GMAIL_SIGNAL

    repository, options = ctx.repository, ctx.options
    evening = ctx.window.endswith("-pm")
    if evening and not options.evening_digest:
        return {"status": "skipped", "reason": "evening digest disabled"}
    profile = _profile(ctx)
    profile_hash = candidate_profile_hash(profile) if profile else None
    rows = review_rows(repository, profile_hash, ctx.deps.settings.openai_model)
    _, shortlisted = shortlist_rows(rows, options.score_limit)
    progress = repository.collect_progress(ctx.window)
    score_run = repository.last_stage_run("score", ("success", "partial"), ctx.window)
    score = json.loads(score_run["detail_json"]) if score_run else {}
    errors = []
    pending = [
        name for name, row in progress.items()
        if row["status"] not in SOURCE_DONE and row["attempts"] < options.max_source_attempts
    ]
    if not progress:
        errors.append("No collection recorded for this window")
    elif pending:
        errors.append(f"Collection incomplete: {len(pending)} sources pending")
    signal = repository.health_signals().get(GMAIL_SIGNAL)
    if signal and signal["active"]:
        errors.append("Gmail needs re-authorization (invalid_grant)")
    report = {
        "inserted": sum(int(row["inserted"]) for row in progress.values()),
        "shortlisted": len(shortlisted),
        "scoring": {
            "requested": bool(options.score_limit),
            "scored": int(score.get("scored", 0)),
            "failed": int(score.get("failed", 0)),
        },
        "estimated_cost_usd": repository.ai_spend_for_day(ctx.day),
        "sources": [
            {"name": name, "status": row["status"], "jobs": row["item_count"]}
            for name, row in progress.items()
        ],
        "errors": errors,
        "telegram": "disabled",
        "telegram_sent_this_run": False,
    }
    _deliver(
        repository, report, shortlisted, ctx.deps.telegram, ctx.deps.chat_id, ctx.day,
        ctx.deps.output, window=ctx.window, skip_if_empty=evening,
        extra_lines=_export_line(ctx),
    )
    delivery = report["telegram"]
    failed = delivery in {"failed", "unknown"}
    return {
        "status": "failed" if failed else "success",
        "telegram": delivery,
        "sent_this_run": report["telegram_sent_this_run"],
        "shortlisted": report["shortlisted"],
        "newly_relevant": report.get("newly_relevant", 0),
        "alert_items": report.get("alert_items", 0),
        "errors": report["errors"][:20],
    }


def backup_document(repository, created_at: datetime) -> tuple[str, bytes]:
    """Gzipped JSON of every table (same document format as backups._export_json)."""
    document = {
        "format": "job-radar-json-backup",
        "version": 1,
        "created_at": created_at.isoformat(),
        "tables": repository.export_tables(),
    }
    raw = json.dumps(document, ensure_ascii=False, default=str).encode()
    name = f"job-radar-{created_at.strftime('%Y%m%dT%H%M%S')}.json.gz"
    return name, gzip.compress(raw, mtime=0)


def _weekly_backup(ctx: StageContext) -> str:
    from job_radar.agents.outbox import chat_hash
    from job_radar.telegram import TelegramRejectedRequest

    telegram, chat_id = ctx.deps.telegram, ctx.deps.chat_id
    if not ctx.options.telegram_backup:
        return "disabled"
    if telegram is None or not chat_id or not hasattr(telegram, "send_document"):
        return "no_telegram"
    now = ctx.deps.now()
    year, week, _ = now.astimezone(VIENNA).isocalendar()
    key = f"backup:{year}-W{week:02d}:{chat_hash(chat_id)}"
    existing = ctx.repository.notification(key)
    if existing and existing["status"] in {"sent", "unknown"}:
        return f"already_{existing['status']}"
    name, content = backup_document(ctx.repository, now)
    metadata = {
        "filename": name, "bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }
    ctx.repository.reserve_notification(key, json.dumps(metadata))
    ctx.repository.mark_notification_unknown(key)
    try:
        message_id = telegram.send_document(
            chat_id, name, content,
            caption=f"Job Radar weekly backup {year}-W{week:02d} ({len(content)} bytes)",
        )
    except TelegramRejectedRequest:
        ctx.repository.mark_notification_pending(key)
        return "rejected"
    except Exception:
        return "unknown"
    ctx.repository.mark_notification_sent(key, message_id)
    return "sent"


def stage_maintenance(ctx: StageContext) -> dict:
    errors = []
    try:
        backup = _weekly_backup(ctx)
    except Exception as error:
        backup = "failed"
        errors.append(f"Backup: {error_label(error)}")
    if backup in {"rejected", "unknown"}:
        errors.append(f"Backup delivery {backup}")
    cutoff = (ctx.deps.now() - timedelta(days=60)).isoformat()
    pruned = ctx.repository.prune_operational(cutoff)
    return {
        "status": "partial" if errors else "success",
        "backup": backup,
        "pruned": pruned,
        "errors": errors,
    }


HANDLERS: dict[str, Callable[[StageContext], dict]] = {
    "collect": stage_collect,
    "screen": stage_screen,
    "score": stage_score,
    "crew": stage_crew,
    "digest": stage_digest,
    "maintenance": stage_maintenance,
}


def _alerts(ctx: StageContext) -> dict:
    from job_radar.health import evaluate_health, send_alerts

    health = evaluate_health(
        ctx.repository, ctx.deps.now(), ctx.deps.settings.ai_daily_budget_usd
    )
    return send_alerts(ctx.repository, ctx.deps.telegram, ctx.deps.chat_id, health, ctx.day)


def run_stage(name: str, deps: StageDeps, *, budget_seconds: float | None = None) -> dict:
    """Run one stage under the database lock; returns a JSON-safe summary.

    ``status`` is success | partial | noop | skipped | failed | busy.
    """
    if name not in HANDLERS:
        raise ValueError(f"Unknown stage {name!r}; use one of {', '.join(STAGES)}")
    started = deps.clock()
    now = deps.now()
    window, day = run_window(now), vienna_day(now)
    budget = budget_seconds if budget_seconds is not None else deps.options.budget_seconds
    lock_name = "maintenance" if name == "maintenance" else PIPELINE_LOCK
    guarded = ("maintenance",) if name == "maintenance" else PIPELINE_STAGES
    deps.output.mkdir(parents=True, exist_ok=True)
    with JobRepository(deps.database) as repository:
        try:
            with pipeline_lock(repository, lock_name, ttl_seconds=STAGE_LEASE_SECONDS):
                stale = (now - timedelta(seconds=STAGE_LEASE_SECONDS)).isoformat()
                repository.interrupt_stale_stage_runs(guarded, stale)
                run_id = repository.start_stage_run(window, name)
                ctx = StageContext(repository, deps, window, day, started + budget)
                try:
                    result = HANDLERS[name](ctx)
                except Exception as error:
                    result = {"status": "failed", "errors": [f"{name}: {error_label(error)}"]}
                repository.finish_stage_run(
                    run_id, result["status"], result, "; ".join(result.get("errors", []))
                )
                try:
                    result["alerts"] = _alerts(ctx)
                except Exception as error:
                    result["alerts"] = {"error": error_label(error)}
        except RunAlreadyActiveError:
            result = {"status": "busy"}
    summary = {
        "stage": name,
        "window": window,
        "duration_ms": int((deps.clock() - started) * 1000),
        **result,
    }
    log_event(
        "stage",
        **{
            key: summary.get(key)
            for key in (
                "stage", "window", "status", "duration_ms", "complete", "attempted",
                "remaining", "inserted", "telegram", "backup",
            )
            if key in summary
        },
        error_count=len(result.get("errors", [])),
    )
    return summary


def stage_status(repository, now: datetime | None = None, limit: int = 30) -> dict:
    """Recent stage runs and the current window's collection progress (no secrets)."""
    from job_radar.health import evaluate_health

    now = now or datetime.now(timezone.utc)
    window = run_window(now)
    progress = repository.collect_progress(window)
    by_status: dict[str, int] = {}
    for row in progress.values():
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
    runs = []
    for run in repository.stage_runs(limit=limit):
        detail = json.loads(run["detail_json"] or "{}")
        runs.append(
            {
                "id": run["id"], "window": run["run_window"], "stage": run["stage"],
                "status": run["status"], "started_at": run["started_at"],
                "ended_at": run["ended_at"], "error": run["error"][:300],
                "detail": {
                    key: value for key, value in detail.items()
                    if key not in {"results", "errors", "alerts"}
                },
            }
        )
    return {
        "window": window,
        "collect_progress": {"sources": len(progress), "by_status": by_status},
        "runs": runs,
        "health": evaluate_health(repository, now),
    }


# ---------------------------------------------------------------- production wiring


def output_directory() -> Path:
    """Writable scratch space: /tmp on Vercel (read-only code directory)."""
    configured = os.getenv("JOB_RADAR_OUTPUT_DIR", "").strip()
    if configured:
        return Path(configured)
    if os.getenv("VERCEL"):
        return Path("/tmp/job-radar")
    return Path("outputs/daily")


def production_deps(settings: Settings | None = None, options: StageOptions | None = None):
    """Real clients from the environment; HTTP transport only (no Playwright)."""
    settings = settings or Settings.from_env()
    options = options or StageOptions.from_env()
    database = settings.database
    if os.getenv("VERCEL") and not settings.database_url:
        raise RuntimeError("DATABASE_URL is required on Vercel")
    telegram = None
    if settings.telegram_bot_token and settings.telegram_chat_id:
        from job_radar.telegram import TelegramApiClient

        telegram = TelegramApiClient(settings.telegram_bot_token)

    def gmail():
        from job_radar.gmail import gmail_service, gmail_service_from_token_json

        if settings.gmail_token_json:
            return gmail_service_from_token_json(settings.gmail_token_json)
        return gmail_service(settings.credentials_path, settings.token_path, interactive=False)

    gmail_configured = bool(settings.gmail_token_json) or settings.token_path.is_file()

    def fetch_emails(limit):
        from job_radar.gmail import fetch_messages

        query = f"newer_than:{options.email_days}d {ALERT_SENDERS_QUERY}"
        return fetch_messages(gmail(), query, limit=limit)

    def fetch_replies():
        from job_radar.agents.inbox import gmail_query
        from job_radar.gmail import fetch_messages

        return fetch_messages(gmail(), gmail_query(options.inbox_days), limit=options.inbox_limit)

    from job_radar.http import HttpClient

    search_client = HttpClient(15, 2, 1)
    # Official board APIs: one attempt each, the next invocation retries failures.
    board_client = HttpClient(12, 1, 0)

    def collect(source, max_seconds):
        from job_radar.collection import collect_search

        if hasattr(source, "company"):
            from job_radar.sources.ats import collect_board

            return collect_board(board_client, source.company)
        return collect_search(
            search_client, source.url, limit=options.search_limit,
            max_pages=options.search_pages,
            details=options.search_details, max_seconds=max(5, min(120, int(max_seconds))),
        )

    def provider_factory():
        if not settings.openai_api_key:
            return None
        from job_radar.ai import OpenAIProvider

        return OpenAIProvider(
            settings.openai_api_key, settings.openai_model,
            timeout_seconds=settings.openai_timeout_seconds,
            max_retries=settings.openai_max_retries,
            max_output_tokens=settings.openai_max_output_tokens,
            max_input_bytes=settings.openai_max_input_bytes,
            base_url=settings.openai_base_url or None,
        )

    def board_verifier_factory():
        from job_radar.agents.scout import default_board_verifier

        return default_board_verifier(HttpClient(12, 1, 0))

    return StageDeps(
        database=database,
        settings=settings,
        options=options,
        output=output_directory(),
        telegram=telegram,
        chat_id=settings.telegram_chat_id,
        fetch_emails=fetch_emails if gmail_configured else None,
        fetch_replies=fetch_replies if gmail_configured else None,
        collect=collect,
        provider_factory=provider_factory,
        board_verifier_factory=board_verifier_factory,
    )
