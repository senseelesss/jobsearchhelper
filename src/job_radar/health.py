"""Health evaluation for /api/health and deduplicated Telegram alerts (M6).

Output carries only statuses, timestamps, counts and stage names: never config
values, vacancy data, chat IDs or error bodies.
"""

from datetime import datetime, timedelta, timezone

COLLECT_STALE_HOURS = 36
COLLECT_OK = ("success", "partial", "noop")
FAILED = {"failed", "interrupted"}
GMAIL_SIGNAL = "gmail_invalid_grant"


def _parse(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def evaluate_health(repository, now: datetime | None = None, budget_usd=None) -> dict:
    now = now or datetime.now(timezone.utc)
    checks: dict[str, dict] = {}
    last = repository.last_stage_run("collect", COLLECT_OK)
    if last:
        moment = _parse(last["ended_at"] or last["started_at"])
        age = (now - moment).total_seconds() / 3600 if moment else None
        checks["collect"] = {
            "ok": age is not None and age <= COLLECT_STALE_HOURS,
            "last_success_at": moment.isoformat() if moment else None,
            "age_hours": round(age, 1) if age is not None else None,
        }
    else:
        first = repository.earliest_stage_run_at()
        earliest = _parse(first) if first else None
        fresh = earliest is not None and now - earliest <= timedelta(hours=COLLECT_STALE_HOURS)
        checks["collect"] = {
            "ok": fresh,
            "last_success_at": None,
            "note": "awaiting first collect" if fresh else "no successful collect",
        }
    failing = []
    for stage in sorted(repository.stage_names()):
        recent = repository.stage_runs(limit=2, stage=stage)
        if len(recent) == 2 and all(run["status"] in FAILED for run in recent):
            failing.append(stage)
    checks["stages"] = {"ok": not failing, "failed_twice": failing}
    unknown = repository.unknown_notification_count()
    checks["telegram_outbox"] = {"ok": unknown == 0, "unknown_deliveries": unknown}
    gmail = repository.health_signals().get(GMAIL_SIGNAL)
    checks["gmail"] = {"ok": not (gmail and gmail["active"])}
    exhausted = False
    if budget_usd is not None:
        from job_radar.ai.budget import budget_day

        exhausted = repository.ai_spend_for_day(budget_day(now)) >= budget_usd
    # A spent budget is expected behaviour (alert only), not an outage.
    checks["ai_budget"] = {"ok": True, "exhausted_today": exhausted}
    healthy = all(check["ok"] for check in checks.values())
    return {"status": "ok" if healthy else "degraded", "checks": checks}


def alert_conditions(health: dict) -> list[tuple[str, str]]:
    """(condition id, message) pairs; condition ids are stable per kind and stage."""
    checks = health["checks"]
    conditions = []
    if not checks["collect"]["ok"]:
        conditions.append(
            ("collect_stale", f"⚠️ Job Radar: no successful collection in {COLLECT_STALE_HOURS} h.")
        )
    for stage in checks["stages"]["failed_twice"]:
        conditions.append(
            (f"stage_failed:{stage}", f"⚠️ Job Radar: stage '{stage}' failed twice in a row.")
        )
    if not checks["gmail"]["ok"]:
        conditions.append(
            (
                "gmail_invalid_grant",
                "⚠️ Job Radar: Gmail authorization expired (invalid_grant). Re-authorize "
                "locally, run gmail-token-export and update GMAIL_TOKEN_JSON.",
            )
        )
    if checks["ai_budget"]["exhausted_today"]:
        conditions.append(
            (
                "ai_budget_exhausted",
                "ℹ️ Job Radar: today's AI budget (AI_DAILY_BUDGET_USD) is spent; "
                "AI stages resume tomorrow.",
            )
        )
    return conditions


def send_alerts(repository, telegram, chat_id: str, health: dict, day: str) -> dict:
    """At most one message per condition per Vienna day, through the outbox."""
    from job_radar.agents.outbox import chat_hash, send_once

    results = {}
    if telegram is None or not chat_id:
        return results
    for condition, text in alert_conditions(health):
        key = f"alert:{condition}:{day}:{chat_hash(chat_id)}"
        results[condition] = send_once(repository, telegram, chat_id, key, text)
    return results
