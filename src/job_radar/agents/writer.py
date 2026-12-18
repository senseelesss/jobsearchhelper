"""Writer agent: tailored cover letters for the best new vacancies."""

from dataclasses import dataclass, field

from job_radar.agents.outbox import chat_hash, send_once

WRITE_FOR = {"strong_apply", "apply"}


@dataclass
class WriterResult:
    selected: int = 0
    drafted: int = 0
    cached: int = 0
    failed: int = 0
    delivered: int = 0
    estimated_cost_usd: float = 0.0
    errors: list[str] = field(default_factory=list)


def _targets(rows, min_score):
    from job_radar.daily import _reviewable

    return [
        row
        for row in rows
        if _reviewable(row)
        and row.get("score_status") == "success"
        and (
            row.get("recommendation") in WRITE_FOR
            or (row.get("recommendation") == "review" and (row.get("match_score") or 0) >= min_score)
        )
    ]


def render_letter(row, draft) -> str:
    language = {"de": "Deutsch", "en": "English"}.get(draft["cover_letter_language"], "")
    lines = [
        f"✍️ Cover letter · {row['title'][:120]} · {row['company'][:80]}",
        f"Match: {row.get('match_score')}/100 · {row.get('recommendation')}"
        + (f" · {language}" if language else ""),
        row["url"],
        "",
        draft["cover_letter"].strip(),
    ]
    recruiter = (draft.get("recruiter_message") or "").strip()
    if recruiter:
        lines += ["", "— Recruiter message —", recruiter]
    lines += ["", "Перевір факти перед відправкою. Після подачі натисни Applied."]
    return "\n".join(lines)


def writer_agent(
    repository,
    provider,
    profile,
    *,
    telegram=None,
    chat_id="",
    limit=3,
    min_score=60,
    input_cost_per_million=0,
    output_cost_per_million=0,
) -> WriterResult:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.daily import review_rows
    from job_radar.matching import application_queue, draft_jobs

    result = WriterResult()
    if provider is None or not limit:
        return result
    profile_hash = candidate_profile_hash(profile)
    rows = review_rows(repository, profile_hash, provider.model)
    chat = chat_hash(chat_id)
    pending = [
        row
        for row in _targets(rows, min_score)
        if not repository.connection.execute(
            "SELECT 1 FROM notification_outbox WHERE notification_key=? AND status IN ('sent','unknown')",
            (f"writer:{row['semantic_key']}:{chat}",),
        ).fetchone()
    ]
    pending.sort(key=lambda row: -(row.get("match_score") or 0))
    pending = pending[:limit]
    result.selected = len(pending)
    if not pending:
        return result
    keys = {row["semantic_key"] for row in pending}
    summary = draft_jobs(
        repository,
        provider,
        profile,
        recommendations={"strong_apply", "apply", "review"},
        limit=limit,
        semantic_keys=keys,
        review_min_score=min_score,
        input_cost_per_million=input_cost_per_million,
        output_cost_per_million=output_cost_per_million,
    )
    result.drafted = summary.ready
    result.cached = summary.cached
    result.failed = summary.failed
    result.estimated_cost_usd = summary.estimated_cost_usd
    result.errors.extend(f"Writer: {error}" for error in summary.errors)
    drafts = {
        row["semantic_key"]: row
        for row in application_queue(
            repository, all_active=True, profile_hash=profile_hash, model=provider.model
        )
        if row["draft_status"] == "ready" and row["cover_letter"]
    }
    for row in pending:
        draft = drafts.get(row["semantic_key"])
        if not draft:
            continue
        buttons = {
            "inline_keyboard": [
                [
                    {"text": "✅ Applied", "callback_data": f"applyjob:{row['application_key']}"},
                    {"text": "Skip", "callback_data": f"skipjob:{row['application_key']}"},
                ]
            ]
        }
        status = send_once(
            repository,
            telegram,
            chat_id,
            f"writer:{row['semantic_key']}:{chat}",
            render_letter(row, draft),
            buttons,
        )
        if status == "sent":
            result.delivered += 1
        elif status in {"failed", "unknown"}:
            result.errors.append(f"Writer: Telegram delivery {status}")
    return result
