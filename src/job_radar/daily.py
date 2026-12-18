"""Bounded multi-source cycle with durable state and one daily digest."""

import hashlib
import json
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from job_radar.availability import is_expired
from job_radar.errors import error_label
from job_radar.exporting import semantic_groups
from job_radar.ingestion import ingest_observations
from job_radar.parsers import parse_email
from job_radar.locks import CLI_LEASE_SECONDS, pipeline_lock
from job_radar.screening import load_rules
from job_radar.storage import JobRepository
from job_radar.work_hours import assess_hours


def review_rows(repository, profile_hash=None, model=None):
    from job_radar.matching import application_queue

    scoring = {
        row["semantic_key"]: row
        for row in application_queue(
            repository, all_active=True, profile_hash=profile_hash, model=model
        )
    }
    rows = []
    for group in semantic_groups(repository.all()):
        row = dict(group[0])
        state = repository.application_for(row["dedupe_key"])
        row.update(application_state=state["state"], application_revision=state["revision"])
        row["application_key"] = state.get("dedupe_key", row["dedupe_key"])
        current = scoring.get(row["semantic_key"], {})
        for key in (
            "match_score",
            "recommendation",
            "score_confidence",
            "provisional",
            "score_status",
        ):
            row[key] = current.get(key)
        row.update(assess_hours(row))
        row["alternate_source_urls"] = [x["url"] for x in group[1:]]
        row["source_keys"] = [x["dedupe_key"] for x in group]
        rows.append(row)
    from job_radar.agents.triage import attach_triage

    attach_triage(repository, rows)
    return rows


def _reviewable(row):
    return (
        not is_expired(row)
        and (row.get("effective_status") or row["screening_status"]) in {"eligible", "review"}
        and row["application_state"] in {"not_applied", "saved"}
        and row["hours_status"] != "full_time_only"
    )


def _already_alerted(repository, row, chat_hash):
    # Both native identities and the current semantic identity survive canonical switches.
    for key in row["source_keys"]:
        if repository.daily_item_alerted(chat_hash, key, row["semantic_key"]):
            return True
    legacy = repository.telegram_delivery(row["semantic_key"])
    if legacy and legacy["delivery_status"] in {"delivered", "applied", "skipped"}:
        return True
    # Upgrade compatibility: older daily digests stored text but no item identities.
    urls = {row["url"], *row["alternate_source_urls"]}
    for old in repository.delivered_daily_payloads(chat_hash):
        if urls.intersection(json.loads(old).get("text", "").splitlines()):
            return True
    return False


def _write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    temporary.replace(path)


# More sources than this are summarized by status instead of one line each.
SOURCE_LINES_LIMIT = 12


def source_summary(sources) -> str:
    """One line per source, or status counts plus failing names for long lists."""
    if len(sources) <= SOURCE_LINES_LIMIT:
        return "\n".join(f"{x['name']}: {x['status']} ({x['jobs']})" for x in sources)
    counts: dict[str, int] = {}
    for source in sources:
        counts[source["status"]] = counts.get(source["status"], 0) + 1
    jobs = sum(int(source.get("jobs") or 0) for source in sources)
    text = f"Sources: {len(sources)} · jobs seen: {jobs} · " + ", ".join(
        f"{status} {count}" for status, count in sorted(counts.items())
    )
    failing = [
        source["name"]
        for source in sources
        if source["status"] not in {"success", "empty", "partial"}
    ]
    if failing:
        text += "\nNeeds attention: " + ", ".join(failing[:10])
        if len(failing) > 10:
            text += f" (+{len(failing) - 10} more)"
    return text


def chat_digest_hash(chat_id: str) -> str:
    return hashlib.sha256(chat_id.encode()).hexdigest()[:16]


def _deliver(
    repository, report, rows, telegram, chat_id, day, output, *,
    window=None, skip_if_empty=False, extra_lines=(),
):
    from job_radar.telegram import TelegramRejectedRequest

    window = window or day
    chat_hash = chat_digest_hash(chat_id)
    report["unknown_deliveries"] = repository.unknown_daily_notifications(chat_hash)
    if report["unknown_deliveries"]:
        report["errors"].append("Unresolved Telegram delivery; inspect outbox before recovery")
    candidates = [row for row in rows if not _already_alerted(repository, row, chat_hash)]
    report["newly_relevant"] = len(candidates)
    text = (
        f"Job Radar · {window}\nNew source listings: {report['inserted']} · "
        f"shortlisted: {report['shortlisted']} · not alerted: {len(candidates)}\n"
        f"Scored: {report['scoring']['scored']} · failed: {report['scoring']['failed']}\n"
        f"Estimated API cost: ${report['estimated_cost_usd']:.6f}\n"
    )
    text += source_summary(report["sources"])
    if report["errors"]:
        text += "\nPartial results: " + "; ".join(report["errors"])
    else:
        text += "\nCollection completed within configured limits."
    if not report["scoring"]["requested"]:
        text += "\nRule-based shortlist; AI scoring disabled."
    # Bound the preamble too; errors never contain raw external response bodies.
    text = text[:1800]
    for line in extra_lines:
        text += "\n" + line
    buttons, selected = [], []
    for row in candidates[:8]:
        score = row.get("match_score")
        label = (
            f"Technical match: {score}/100" if score is not None else "Technical match: unscored"
        )
        if row.get("provisional") and score is not None:
            label += " (provisional)"
        triage = ""
        if row.get("triage_verdict"):
            triage = f"AI triage: {row['triage_verdict']} — {row.get('triage_reason', '')[:120]}\n"
        line = (
            f"\n\n{row['title'][:120]} · {row['company'][:80]}\n{label}\n"
            f"Hours: {row['hours_status']}\n{triage}{row['url']}"
        )
        if len((text + line).encode("utf-16-le")) // 2 > 3800:
            break
        text += line
        selected.append(row)
        from job_radar.telegram import application_callback

        buttons.append(
            [
                {
                    "text": f"Applied: {row['title'][:25]}",
                    "callback_data": application_callback("applyjob", row["application_key"]),
                },
                {
                    "text": "Skip",
                    "callback_data": application_callback("skipjob", row["application_key"]),
                },
            ]
        )
    output.mkdir(parents=True, exist_ok=True)
    (output / "telegram-preview.txt").write_text(text)
    report["preview_items"] = len(selected)
    report["alert_items"] = 0
    if telegram is None:
        return
    if skip_if_empty and not selected:
        report["telegram"] = "nothing_new"
        return
    key = f"daily:{window}:{chat_hash}"
    # Reserve item identities and the immutable payload atomically before any remote call.
    repository.reserve_notification(
        key,
        json.dumps(
            {
                "text": text,
                "reply_markup": {"inline_keyboard": buttons} if buttons else None,
            },
            ensure_ascii=False,
        ),
        [
            (chat_hash, source_key, row["semantic_key"])
            for row in selected
            for source_key in row["source_keys"]
        ],
    )
    pending = repository.notification(key)
    if pending["status"] != "pending":
        report["telegram"] = pending["status"]
        report["telegram_sent_this_run"] = False
        if pending["status"] == "unknown":
            report["errors"].append("Prior Telegram send is unknown; inspect before recovery")
        return
    repository.mark_notification_unknown(key)
    try:
        payload = json.loads(pending["payload"])
        message_id = telegram.send_message(chat_id, payload["text"], payload["reply_markup"])
        repository.mark_notification_sent(key, message_id)
        report["telegram"] = "sent"
        report["telegram_sent_this_run"] = True
        report["alert_items"] = len((payload.get("reply_markup") or {}).get("inline_keyboard", []))
    except TelegramRejectedRequest:
        repository.mark_notification_pending(key)
        report["errors"].append(
            "Telegram rejected delivery; fix configuration/rate limit and rerun"
        )
        report["telegram"] = "failed"
    except Exception:
        report["errors"].append("Telegram delivery unknown; inspect before recovery")
        report["telegram"] = "unknown"


def collect_emails(repository, fetch_emails, budget_seconds=120, clock=time.monotonic):
    """Parse and store alert emails until the iterator ends or the budget is spent."""
    result = {
        "emails": 0, "inserted": 0, "changed": 0, "unchanged": 0, "errors": [],
        "budget_stopped": False, "invalid_grant": False,
    }
    started = clock()
    try:
        for message in fetch_emails():
            try:
                jobs = [
                    replace(
                        job,
                        connector="gmail",
                        observed_at=datetime.now(timezone.utc).isoformat(),
                    )
                    for job in parse_email(message)
                ]
                stored = repository.upsert_detailed(jobs)
                for job in jobs:
                    repository.record_observation(job)
                for key in ("inserted", "changed", "unchanged"):
                    result[key] += getattr(stored, key)
                result["emails"] += 1
            except Exception as error:
                result["errors"].append(f"Email parse: {error_label(error)}")
            if clock() - started >= budget_seconds:
                result["errors"].append("Email time budget reached; remaining alerts deferred")
                result["budget_stopped"] = True
                break
    except Exception as error:
        if "invalid_grant" in str(error):
            result["invalid_grant"] = True
            reason = "reauthorize Gmail (invalid_grant)"
        else:
            reason = error_label(error)
        result["errors"].append(f"Email: {reason}")
    return result


def collect_source(repository, search, collect):
    """Collect one saved search or board; never raises."""
    try:
        batch = collect(search.url)
        stored = ingest_observations(repository, batch.jobs)
        reason = (
            ""
            if batch.status in {"success", "empty"}
            else f"{search.name}: {batch.status} ({batch.stop_reason})"
        )
        return {
            "name": search.name, "status": batch.status, "jobs": len(batch.jobs),
            "pages": batch.pages_fetched, "stop": batch.stop_reason, "error": reason,
            "inserted": stored.inserted, "changed": stored.changed,
            "unchanged": stored.unchanged,
        }
    except Exception as error:
        return {
            "name": search.name, "status": "failed", "jobs": 0,
            "error": f"{search.name}: {error_label(error)}",
            "inserted": 0, "changed": 0, "unchanged": 0,
        }


def rescreen(repository):
    """Screen rows with outdated rules or a (possibly new) description."""
    rules = load_rules()
    keys = [
        row["dedupe_key"]
        for row in repository.all()
        if row["screening_rules_version"] != rules["version"] or row["description"]
    ]
    return repository.screen_keys(keys)


def shortlist_rows(rows, score_limit):
    """Reviewable rows for the digest; with scoring, only successful good scores."""
    eligible = [row for row in rows if _reviewable(row)]
    shortlisted = [
        row
        for row in eligible
        if not score_limit
        or (
            row.get("score_status") == "success"
            and (
                row.get("recommendation") in {"strong_apply", "apply"}
                or (
                    row.get("recommendation") == "review"
                    and (row.get("match_score") or 0) >= 50
                )
            )
        )
    ]
    shortlisted.sort(
        key=lambda row: (
            row["hours_status"] == "unknown",
            -(row.get("match_score") or 0),
            row["dedupe_key"],
        )
    )
    return eligible, shortlisted


def _triage_stage(
    repository, report, run_id, provider, profile, limit, max_cost_usd,
    input_cost_per_million, output_cost_per_million, progress,
):
    from job_radar.agents.triage import run_triage

    stage = report["triage"]
    errors = []
    if provider is None:
        stage["status"] = "unavailable"
        errors.append("Triage unavailable; check API key and candidate profile")
    else:
        try:
            progress(f"Triage: at most {limit} review vacancies...")
            summary = run_triage(
                repository, provider, profile, limit=limit, max_cost_usd=max_cost_usd,
                input_cost_per_million=input_cost_per_million,
                output_cost_per_million=output_cost_per_million,
            )
            stage.update(
                candidates=summary.candidates, triaged=summary.triaged,
                cached=summary.cached, failed=summary.failed, cooldown=summary.cooldown,
                skipped=summary.skipped, verdicts=summary.verdicts,
                budget_stopped=summary.budget_stopped,
                estimated_cost_usd=summary.estimated_cost_usd, status=summary.status,
            )
            report["estimated_cost_usd"] += summary.estimated_cost_usd
            errors.extend(
                error if error.startswith("Triage") else f"Triage: {error}"
                for error in dict.fromkeys(summary.errors)
            )
        except Exception as error:
            stage["status"] = "failed"
            errors.append(f"Triage: {error_label(error)}")
    report["errors"].extend(errors)
    repository.record_run_stage(
        run_id, "triage", status=stage["status"],
        item_count=int(stage.get("triaged", 0)), error="; ".join(errors),
    )


def daily_cycle(
    database: Path | str,
    searches,
    collect,
    *,
    fetch_emails=None,
    provider=None,
    profile=None,
    score_limit=0,
    telegram=None,
    chat_id="",
    output=Path("outputs/daily"),
    import_workbook=None,
    input_cost_per_million=0,
    output_cost_per_million=0,
    on_progress=None,
    initial_errors=(),
    score_retry_failed=False,
    day=None,
    email_budget_seconds=120,
    triage_limit=0,
    triage_max_cost_usd=0.05,
    ai_daily_budget_usd=None,
):
    def progress(message):
        if on_progress is not None:
            on_progress(message)

    day = day or datetime.now(ZoneInfo("Europe/Vienna")).date().isoformat()
    report = {
        "sources": [],
        "emails": 0,
        "inserted": 0,
        "changed": 0,
        "unchanged": 0,
        "errors": list(initial_errors),
        "estimated_cost_usd": 0,
        "unique_jobs": 0,
        "eligible_for_scoring": 0,
        "shortlisted": 0,
        "review_count": 0,
        "newly_relevant": 0,
        "telegram": "disabled",
        "telegram_sent_this_run": False,
        "triage": {
            "requested": triage_limit > 0,
            "status": "disabled" if not triage_limit else "pending",
        },
        "scoring": {
            "requested": score_limit > 0,
            "scored": 0,
            "cached": 0,
            "failed": 0,
            "skipped": 0,
            "status": "disabled" if not score_limit else "pending",
        },
    }
    output.mkdir(parents=True, exist_ok=True)
    with (
        JobRepository(database) as repository,
        pipeline_lock(repository, ttl_seconds=CLI_LEASE_SECONDS),
    ):
        # The shared lock proves no other pipeline run is active on this database.
        repository.interrupt_stale_runs()
        run_id = repository.start_run(10, False, telegram is None)
        report["run_id"] = run_id
        if provider is not None:
            from job_radar.ai.budget import budgeted

            # Every paid call is recorded in the daily spend ledger and stops at the budget.
            provider = budgeted(
                provider, repository, ai_daily_budget_usd,
                input_cost_per_million, output_cost_per_million,
            )
        rows = []
        try:
            if import_workbook:
                try:
                    import shutil
                    from job_radar.workbook import import_status_edits

                    archive = output / "imports"
                    archive.mkdir(exist_ok=True)
                    digest = hashlib.sha256(import_workbook.read_bytes()).hexdigest()[:16]
                    archived = archive / f"input-{digest}.xlsx"
                    if import_workbook.resolve() != archived.resolve():
                        shutil.copy2(import_workbook, archived)
                    imported = import_status_edits(
                        repository, archived, output / "import-receipt.json"
                    )
                    if any(row["result"] == "rejected" for row in imported):
                        report["errors"].append("Some Excel edits rejected; see import receipt")
                except Exception as error:
                    report["errors"].append(f"Excel import: {error_label(error)}")
            if fetch_emails:
                progress("Reading email alerts...")
                email = collect_emails(repository, fetch_emails, email_budget_seconds)
                email_errors = email["errors"]
                for key in ("inserted", "changed", "unchanged", "emails"):
                    report[key] += email[key]
                report["errors"].extend(email_errors)
                report["sources"].append(
                    {
                        "name": "gmail",
                        "status": "failed" if email_errors else "success",
                        "jobs": report["inserted"] + report["changed"] + report["unchanged"],
                        "emails": report["emails"],
                    }
                )
                repository.record_run_stage(
                    run_id,
                    "email",
                    status="partial" if email_errors else "success",
                    item_count=report["emails"],
                    error="; ".join(email_errors),
                )
            for search in searches:
                progress(f"Collecting {search.name}...")
                outcome = collect_source(repository, search, collect)
                for key in ("inserted", "changed", "unchanged"):
                    report[key] += outcome[key]
                if "pages" in outcome:
                    report["sources"].append(
                        {key: outcome[key] for key in ("name", "status", "jobs", "pages", "stop")}
                    )
                    progress(
                        f"{search.name}: {outcome['status']}, {outcome['jobs']} jobs, "
                        f"{outcome['pages']} pages"
                    )
                else:
                    report["sources"].append({"name": search.name, "status": "failed", "jobs": 0})
                if outcome["error"]:
                    report["errors"].append(outcome["error"])
                repository.record_run_stage(
                    run_id,
                    search.name,
                    status=outcome["status"],
                    item_count=outcome["jobs"],
                    error=outcome["error"],
                )
            progress("Screening vacancies and preparing review files...")
            report["screening"] = rescreen(repository)
            profile_hash = None
            if profile is not None:
                from job_radar.candidate import candidate_profile_hash

                profile_hash = candidate_profile_hash(profile)
            model = provider.model if provider else None
            if triage_limit:
                _triage_stage(
                    repository, report, run_id, provider, profile, triage_limit,
                    triage_max_cost_usd, input_cost_per_million, output_cost_per_million,
                    progress,
                )
            rows = review_rows(repository, profile_hash, model)
            # Triage-eligible review rows are scored like rule-eligible ones.
            score_keys = {
                row["semantic_key"]
                for row in rows
                if _reviewable(row) and row["effective_status"] == "eligible"
            }
            report["eligible_for_scoring"] = len(score_keys)
            if score_limit:
                if provider is None:
                    report["scoring"]["status"] = "unavailable"
                    report["errors"].append(
                        "Scoring unavailable; check API key and candidate profile"
                    )
                else:
                    from job_radar.matching import score_jobs

                    try:
                        progress(f"Scoring at most {score_limit} eligible vacancies...")
                        result = score_jobs(
                            repository,
                            provider,
                            profile or {},
                            only=None,
                            limit=score_limit,
                            retry_failed=score_retry_failed,
                            semantic_keys=score_keys,
                            retry_after_seconds=86400,
                            input_cost_per_million=input_cost_per_million,
                            output_cost_per_million=output_cost_per_million,
                        )
                        report["estimated_cost_usd"] += result.estimated_cost_usd
                        report["cost_may_exclude_failed_requests"] = result.failed > 0
                        report["scoring"].update(
                            scored=result.scored,
                            cached=result.cached,
                            failed=result.failed,
                            skipped=result.skipped,
                            status="partial" if result.failed else "success",
                        )
                        report["errors"].extend(f"Scoring: {e}" for e in result.errors)
                    except Exception as error:
                        report["scoring"]["status"] = "failed"
                        report["errors"].append(f"Scoring: {error_label(error)}")
                repository.record_run_stage(
                    run_id,
                    "scoring",
                    status=report["scoring"]["status"],
                    item_count=report["scoring"]["scored"],
                    error="; ".join(e for e in report["errors"] if e.startswith("Scoring")),
                )
            rows = review_rows(repository, profile_hash, model)
            report["eligible_score_states"] = {
                state: sum(
                    row["semantic_key"] in score_keys and row.get("score_status") == state
                    for row in rows
                )
                for state in ("success", "failed", "not_started")
            }
            report["total_source_jobs"] = len(repository.all())
            report["unique_jobs"] = len(rows)
            report["discovered"] = report["inserted"] + report["changed"] + report["unchanged"]
            _write_json(output / "vacancies.json", rows)
            try:
                from job_radar.workbook import export_workbook

                report["workbook"] = str(export_workbook(rows, output / "vacancies.xlsx"))
            except Exception as error:
                report["errors"].append(f"Excel export: {error_label(error)}")
        except Exception as error:
            report["errors"].append(f"Daily cycle: {error_label(error)}")
        eligible, shortlisted = shortlist_rows(rows, score_limit)
        report["review_count"] = len(eligible)
        report["shortlisted"] = len(shortlisted)
        try:
            _deliver(repository, report, shortlisted, telegram, chat_id, day, output)
        except Exception as error:
            report["errors"].append(f"Digest: {error_label(error)}")
            report["telegram"] = "failed" if telegram else "disabled"
        repository.record_run_stage(
            run_id,
            "telegram",
            status=report["telegram"],
            item_count=int(report["telegram_sent_this_run"]),
        )
        report["status"] = "partial" if report["errors"] else "success"
        repository.finish_run(
            run_id,
            status=report["status"],
            counts=report,
            estimated_cost_usd=report["estimated_cost_usd"],
            error="; ".join(report["errors"]),
        )
        try:
            from job_radar.backups import backup_database

            report["backup"] = str(backup_database(database, output / "backups"))
        except Exception as error:
            report["errors"].append(f"Backup: {error_label(error)}")
            report["status"] = "partial"
        repository.finish_run(
            run_id,
            status=report["status"],
            counts=report,
            estimated_cost_usd=report["estimated_cost_usd"],
            error="; ".join(report["errors"]),
        )
        (output / "runs").mkdir(exist_ok=True)
        _write_json(output / "runs" / f"run-{run_id}.json", report)
        _write_json(output / "report.json", report)
    return report
