"""Run the agent crew after ``daily``: writer → inbox → coach → scout, each isolated."""

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from job_radar.errors import error_label


def run_crew(
    database: Path | str,
    *,
    output=Path("outputs/daily"),
    **options,
):
    """CLI entry: hold the pipeline lock, run every agent, write crew-report.json."""
    from job_radar.locks import CLI_LEASE_SECONDS, pipeline_lock
    from job_radar.storage import JobRepository

    with (
        JobRepository(database) as repository,
        pipeline_lock(repository, ttl_seconds=CLI_LEASE_SECONDS),
    ):
        report = crew_agents(repository, **options)
    output.mkdir(parents=True, exist_ok=True)
    path = output / "crew-report.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    temporary.replace(path)
    return report


def crew_agents(
    repository,
    *,
    provider=None,
    profile=None,
    telegram=None,
    chat_id="",
    fetch_replies=None,
    searches_path: Path | None = None,
    writer_limit=3,
    writer_min_score=60,
    inbox_limit=50,
    coach_every_days=7,
    coach_force=False,
    coach_auto_add=False,
    input_cost_per_million=0,
    output_cost_per_million=0,
    on_progress=None,
    companies_path: Path | None = None,
    verify_board=None,
    scout_every_days=7,
    scout_force=False,
    scout_auto_add=False,
    scout_max_new=5,
    ai_daily_budget_usd=None,
    deadline=None,
    clock=None,
):
    """Writer → inbox → coach → scout on an open repository; each agent isolated.

    ``deadline`` (a ``clock()`` value) stops new paid calls and board probes so a
    serverless invocation ends inside its time limit.
    """
    import time

    from job_radar.agents.coach import coach_agent
    from job_radar.agents.inbox import inbox_agent
    from job_radar.agents.outbox import ensure_schema
    from job_radar.agents.scout import scout_agent
    from job_radar.agents.writer import writer_agent
    from job_radar.ai.budget import budgeted, with_deadline

    clock = clock or time.monotonic

    def progress(message):
        if on_progress:
            on_progress(message)

    def expired():
        return deadline is not None and clock() >= deadline

    report = {"started_at": datetime.now(timezone.utc).isoformat(), "errors": []}
    if verify_board is not None and deadline is not None:
        probe = verify_board

        def verify_board(ats, slug, instance=""):
            if expired():
                raise TimeoutError("Stage time budget reached")
            return probe(ats, slug, instance)

    ensure_schema(repository)
    # Spend ledger + optional hard daily budget for every paid agent call.
    provider = budgeted(
        provider, repository, ai_daily_budget_usd,
        input_cost_per_million, output_cost_per_million,
    )
    provider = with_deadline(provider, deadline, clock)
    if provider is not None and profile:
        progress(f"Writer agent: up to {writer_limit} cover letters...")
        try:
            result = writer_agent(
                repository, provider, profile, telegram=telegram, chat_id=chat_id,
                limit=writer_limit, min_score=writer_min_score,
                input_cost_per_million=input_cost_per_million,
                output_cost_per_million=output_cost_per_million,
            )
            report["writer"] = asdict(result)
            report["errors"] += result.errors
        except Exception as error:
            report["errors"].append(f"Writer: {error_label(error)}")
    else:
        report["writer"] = "disabled (no AI provider or profile)"
    if fetch_replies is not None:
        progress("Inbox agent: checking employer replies...")
        try:
            result = inbox_agent(
                repository, fetch_replies, telegram=telegram, chat_id=chat_id,
                limit=inbox_limit,
            )
            report["inbox"] = asdict(result)
            report["errors"] += result.errors
        except Exception as error:
            reason = "reauthorize Gmail (invalid_grant)" if "invalid_grant" in str(error) \
                else error_label(error)
            report["errors"].append(f"Inbox: {reason}")
    else:
        report["inbox"] = "disabled"
    progress("Coach agent...")
    try:
        result = coach_agent(
            repository, provider, profile, telegram=telegram, chat_id=chat_id,
            searches_path=searches_path, auto_add=coach_auto_add,
            every_days=coach_every_days, force=coach_force,
            input_cost_per_million=input_cost_per_million,
            output_cost_per_million=output_cost_per_million,
        )
        report["coach"] = asdict(result)
        report["errors"] += result.errors
    except Exception as error:
        report["errors"].append(f"Coach: {error_label(error)}")
    if provider is not None:
        progress("Scout agent...")
        try:
            result = scout_agent(
                repository, provider, profile, verify_board=verify_board,
                companies_path=companies_path, telegram=telegram, chat_id=chat_id,
                auto_add=scout_auto_add, max_new=scout_max_new,
                every_days=scout_every_days, force=scout_force,
                input_cost_per_million=input_cost_per_million,
                output_cost_per_million=output_cost_per_million,
            )
            report["scout"] = asdict(result)
            report["errors"] += result.errors
        except Exception as error:
            report["errors"].append(f"Scout: {error_label(error)}")
    else:
        report["scout"] = "disabled (no AI provider)"
    report["status"] = "partial" if report["errors"] else "success"
    return report
