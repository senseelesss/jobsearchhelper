"""Coach agent: weekly funnel report and search-strategy suggestions."""

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from job_radar.agents.outbox import chat_hash, ensure_schema, last_seen_at, mark_seen, send_once

MAX_ENABLED_SEARCHES = 8


@dataclass
class CoachResult:
    ran: bool = False
    reason: str = ""
    stats: dict = field(default_factory=dict)
    suggestions: list[str] = field(default_factory=list)
    added_searches: list[str] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    notified: bool = False
    errors: list[str] = field(default_factory=list)


def weekly_stats(repository, since: str) -> dict:
    new_jobs = repository.jobs_created_since(since)
    events = Counter(repository.application_event_states_since(since))
    states = Counter(repository.application_states())
    scores = [
        row for row in repository.latest_job_scores() if row["score_status"] == "success"
    ]
    recent = [row for row in scores if row["created_at"] >= since]
    missing = Counter()
    top = []
    for row in scores:
        data = json.loads(row["result_json"])
        if data.get("match_score", 0) >= 60:
            missing.update(item.strip()[:80] for item in data.get("missing_requirements", []))
            top.append((data["match_score"], row["title"]))
    top.sort(reverse=True)
    return {
        "new_source_jobs": new_jobs,
        "scored_this_week": len(recent),
        "good_matches_this_week": sum(
            json.loads(row["result_json"]).get("match_score", 0) >= 60 for row in recent
        ),
        "events_this_week": dict(events),
        "pipeline_states": dict(states),
        "frequent_missing_requirements": [item for item, _ in missing.most_common(8)],
        "best_titles": [title[:100] for _, title in top[:10]],
    }


def search_urls(keywords: str) -> list[tuple[str, str]]:
    slug = "-".join(keywords.lower().split())
    return [
        (
            "linkedin",
            "https://www.linkedin.com/jobs/search/?keywords="
            + quote(keywords, safe="")
            + "&location=Vienna%2C%20Austria&f_E=1%2C2&f_TPR=r604800",
        ),
        # safe="": model output must never add path segments ("../").
        ("karriere", f"https://www.karriere.at/jobs/{quote(slug, safe='')}/wien"),
    ]


def add_searches(path: Path | None, keywords: list[str], repository=None) -> list[str]:
    """Append coach searches; enabled only while the global limit allows it.

    ``path=None`` updates the database ``searches`` config instead of a file.
    """
    import yaml

    from job_radar.searches import load_searches, parse_searches, validate_search_url

    if path is None:
        data = repository.config_value("searches") or {"searches": []}
    else:
        data = yaml.safe_load(path.read_text()) if path.exists() else {"searches": []}
    items = list(data.get("searches", []))
    names = {item.get("name") for item in items}
    urls = {item.get("url") for item in items}
    enabled = sum(item.get("enabled", True) is not False for item in items)
    added = []
    for phrase in keywords:
        for source, url in search_urls(phrase):
            search = validate_search_url(url, f"coach-{source}-{'-'.join(phrase.lower().split())}"[:80])
            if search.name in names or search.url in urls:
                continue
            on = enabled < MAX_ENABLED_SEARCHES
            items.append({"name": search.name, "url": search.url, "enabled": on})
            enabled += on
            names.add(search.name)
            added.append(search.name + ("" if on else " (вимкнено: ліміт 8)"))
    if added and path is None:
        parse_searches({"searches": items})
        repository.set_config(
            "searches", json.dumps({"searches": items}, ensure_ascii=False, sort_keys=True)
        )
    elif added:
        temporary = path.with_suffix(".pending.yaml")
        temporary.write_text(yaml.safe_dump({"searches": items}, allow_unicode=True, sort_keys=False))
        load_searches(temporary)
        temporary.replace(path)
    return added


def coach_agent(
    repository,
    provider=None,
    profile=None,
    *,
    telegram=None,
    chat_id="",
    searches_path: Path | None = None,
    auto_add=False,
    every_days=7,
    force=False,
    input_cost_per_million=0,
    output_cost_per_million=0,
    now=None,
) -> CoachResult:
    ensure_schema(repository)
    result = CoachResult()
    now = now or datetime.now(timezone.utc)
    previous = last_seen_at(repository, "coach")
    if not force and previous and datetime.fromisoformat(previous) > now - timedelta(days=every_days):
        result.reason = "not due"
        return result
    since = (now - timedelta(days=7)).isoformat()
    result.stats = weekly_stats(repository, since)
    result.ran = True
    lines = [
        "🧭 Coach · тижневий звіт",
        f"Нових вакансій: {result.stats['new_source_jobs']} · оцінено: "
        f"{result.stats['scored_this_week']} · сильних збігів: "
        f"{result.stats['good_matches_this_week']}",
    ]
    events = result.stats["events_this_week"]
    if events:
        lines.append("Цього тижня: " + ", ".join(f"{k}: {v}" for k, v in sorted(events.items())))
    else:
        lines.append("Цього тижня не позначено жодної заявки. Ціль: 5 заявок на тиждень.")
    if provider is not None and hasattr(provider, "advise") and profile:
        current = []
        if searches_path and searches_path.exists():
            import yaml

            current = [
                item.get("url", "")
                for item in (yaml.safe_load(searches_path.read_text()) or {}).get("searches", [])
            ]
        elif searches_path is None:
            current = [
                item.get("url", "")
                for item in (repository.config_value("searches") or {}).get("searches", [])
            ]
        payload = {
            "candidate_profile": {
                key: profile.get(key)
                for key in ("location", "target_roles", "core_skills", "languages", "education")
            },
            "weekly_stats": result.stats,
            "current_searches": current,
        }
        try:
            advice, usage = provider.advise(payload)
            # Bound model output locally; strict schemas avoid length keywords.
            advice.suggested_searches = [
                item for item in advice.suggested_searches[:3]
                if 0 < len(item.keywords.strip()) <= 60
            ]
            advice.skill_gaps = advice.skill_gaps[:5]
            advice.next_actions = advice.next_actions[:4]
            result.estimated_cost_usd = (
                usage.input_tokens * input_cost_per_million
                + usage.output_tokens * output_cost_per_million
            ) / 1_000_000
            lines += ["", advice.summary.strip()]
            if advice.skill_gaps:
                lines += ["", "Прогалини, що повторюються: " + "; ".join(advice.skill_gaps)]
            if advice.next_actions:
                lines += ["", "Що зробити:"] + [f"• {item}" for item in advice.next_actions]
            result.suggestions = [item.keywords.strip() for item in advice.suggested_searches]
            if result.suggestions:
                lines += ["", "Нові пошукові запити:"] + [
                    f"• {item.keywords} — {item.reason}" for item in advice.suggested_searches
                ]
            if auto_add and result.suggestions:
                # No file path: searches live in the database config (Vercel/Postgres).
                result.added_searches = add_searches(
                    searches_path, result.suggestions, repository
                )
                if result.added_searches:
                    lines.append("Додано до щоденного пошуку: " + ", ".join(result.added_searches))
        except Exception as error:
            from job_radar.errors import error_label

            result.errors.append(f"Coach: {error_label(error)}")
    elif result.stats["frequent_missing_requirements"]:
        lines += ["", "Часто бракує: " + "; ".join(result.stats["frequent_missing_requirements"][:5])]
    week = now.strftime("%G-W%V")
    status = send_once(
        repository, telegram, chat_id, f"coach:{week}:{chat_hash(chat_id)}", "\n".join(lines)
    )
    result.notified = status == "sent"
    if status in {"failed", "unknown"}:
        result.errors.append(f"Coach: Telegram delivery {status}")
    if status not in {"failed", "preview"}:
        mark_seen(repository, "coach", week, status)
    return result
