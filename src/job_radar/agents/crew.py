"""Run the agent crew after ``daily``: writer → inbox → coach → scout, each isolated."""

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from job_radar.errors import error_label


def run_crew(
    database: Path,
    *,
    provider=None,
    profile=None,
    telegram=None,
    chat_id="",
    fetch_replies=None,
    searches_path: Path | None = None,
    output=Path("outputs/daily"),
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
):
    from job_radar.agents.coach import coach_agent
    from job_radar.agents.inbox import inbox_agent
    from job_radar.agents.outbox import ensure_schema
    from job_radar.agents.scout import scout_agent
    from job_radar.agents.writer import writer_agent
    from job_radar.ai.budget import budgeted
    from job_radar.runner import RunLock
    from job_radar.storage import JobRepository

    def progress(message):
        if on_progress:
            on_progress(message)

    report = {"started_at": datetime.now(timezone.utc).isoformat(), "errors": []}
    with (
        RunLock(database.with_suffix(database.suffix + ".run.lock")),
        JobRepository(database) as repository,
    ):
        ensure_schema(repository)
        # Spend ledger + optional hard daily budget for every paid agent call.
        provider = budgeted(
            provider, repository, ai_daily_budget_usd,
            input_cost_per_million, output_cost_per_million,
        )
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
    output.mkdir(parents=True, exist_ok=True)
    path = output / "crew-report.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    temporary.replace(path)
    return report
