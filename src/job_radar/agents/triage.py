"""Triage agent (M3): structured AI second opinion for ``review`` vacancies.

Only vacancies whose deterministic screening ended in ``review`` and that have
a full fetched description are sent. The request carries the public job text and
a compact target profile (location, seniority, focus); never email content or
personal contact data. Results are cached by
(description_hash, profile_hash, model, prompt_version) in ``triage_results``.
A failed or schema-invalid answer leaves the vacancy in ``review`` and starts a
24 h cooldown for that cache key.

The screening status itself is never rewritten. ``effective_status`` combines
screening and triage: a triage verdict with confidence >= medium wins for
``review`` rows, but hard rule violations (seniority, expired, ...) and
inconsistent answers are never promoted to ``eligible``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from job_radar.ai.budget import AIBudgetExceeded, estimated_cost
from job_radar.ai.prompts import TRIAGE_PROMPT_VERSION
from job_radar.availability import group_expired, is_expired
from job_radar.enrichment_adapters.common import description_hash
from job_radar.errors import error_label
from job_radar.exporting import semantic_groups

TRIAGE_COOLDOWN_SECONDS = 24 * 3600
MAX_DESCRIPTION_CHARS = 12000
TRUSTED_CONFIDENCE = {"medium", "high"}
MAX_ELIGIBLE_YEARS = 3

# Fallback target profile from AGENTS.md; the private profile may refine
# location, target roles and languages.
TARGET_PROFILE = {
    "location": "Vienna, hybrid Vienna, or remote within Austria",
    "seniority": ["working student", "internship", "junior", "entry level"],
    "focus": [
        "backend", "Python", "Node.js/TypeScript", "automation", "integrations",
        "APIs", "data engineering", "AI automation",
    ],
    "avoid": ["senior", "lead", "principal", "roles requiring extensive experience"],
}


@dataclass
class TriageSummary:
    candidates: int = 0
    triaged: int = 0
    cached: int = 0
    failed: int = 0
    cooldown: int = 0
    skipped: int = 0
    budget_stopped: bool = False
    estimated_cost_usd: float = 0.0
    verdicts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "partial" if self.failed or self.budget_stopped else "success"


def triage_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    """Compact, contact-free target profile sent to the model."""
    summary = dict(TARGET_PROFILE)
    profile = profile or {}
    location = profile.get("location")
    if isinstance(location, str) and location.strip():
        summary["home_location"] = location.strip()[:80]
    roles = [str(item)[:80] for item in profile.get("target_roles") or [] if isinstance(item, str)]
    if roles:
        summary["target_roles"] = roles[:8]
    languages = [
        str(item)[:60] for item in profile.get("languages") or [] if isinstance(item, str)
    ]
    if languages:
        summary["languages"] = languages[:6]
    return summary


def profile_hash(target_profile: dict[str, Any]) -> str:
    canonical = json.dumps(target_profile, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def triage_cache_key(
    vacancy_description_hash: str, target_profile_hash: str, model: str, prompt_version: str
) -> str:
    value = "\n".join((vacancy_description_hash, target_profile_hash, model, prompt_version))
    return hashlib.sha256(value.encode()).hexdigest()


def _has_full_description(row: dict[str, Any]) -> bool:
    return row.get("fetch_status") == "success" and bool(str(row.get("description", "")).strip())


def triage_candidates(repository) -> list[dict[str, Any]]:
    """One full-description ``review`` row per semantic group, unique by description."""
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in semantic_groups(repository.all()):
        if group_expired(group):
            continue
        if any(row["screening_status"] == "eligible" for row in group):
            continue
        rows = [
            row
            for row in group
            if row["screening_status"] == "review"
            and _has_full_description(row)
            and not is_expired(row)
        ]
        if not rows:
            continue
        row = dict(rows[0])
        row["triage_description_hash"] = description_hash(str(row["description"]))
        if row["triage_description_hash"] in seen:
            continue
        seen.add(row["triage_description_hash"])
        candidates.append(row)
    return candidates


def _vacancy_payload(row: dict[str, Any]) -> dict[str, Any]:
    # Public job text only: no snippet from alert emails, URL or source metadata.
    return {
        "title": str(row["title"])[:200],
        "company": str(row["company"])[:120],
        "location": str(row["location"])[:120],
        "description": str(row["description"])[:MAX_DESCRIPTION_CHARS],
    }


def _validated(raw: Any):
    from job_radar.application_models import TriageResult

    if isinstance(raw, TriageResult):
        return TriageResult.model_validate(raw.model_dump())
    if isinstance(raw, (str, bytes)):
        return TriageResult.model_validate_json(raw)
    return TriageResult.model_validate(raw)


def _age_seconds(timestamp: str, now: datetime) -> float:
    moment = datetime.fromisoformat(timestamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (now - moment).total_seconds()


def run_triage(
    repository,
    provider,
    profile: dict[str, Any] | None,
    *,
    limit: int,
    max_cost_usd: float | None = None,
    input_cost_per_million: float = 0,
    output_cost_per_million: float = 0,
    now: datetime | None = None,
) -> TriageSummary:
    summary = TriageSummary()
    if provider is None or limit <= 0 or not hasattr(provider, "triage"):
        return summary
    now = now or datetime.now(timezone.utc)
    target = triage_profile(profile)
    target_hash = profile_hash(target)
    candidates = triage_candidates(repository)
    summary.candidates = len(candidates)
    calls = 0
    for position, row in enumerate(candidates):
        key = triage_cache_key(
            row["triage_description_hash"], target_hash, provider.model, TRIAGE_PROMPT_VERSION
        )
        existing = repository.triage_result(key)
        if existing and existing["status"] == "success":
            summary.cached += 1
            continue
        if existing and _age_seconds(existing["created_at"], now) < TRIAGE_COOLDOWN_SECONDS:
            summary.cooldown += 1
            continue
        if calls >= limit or (
            max_cost_usd is not None and summary.estimated_cost_usd >= max_cost_usd
        ):
            summary.skipped += 1
            continue
        calls += 1
        values = {
            "triage_cache_key": key,
            "semantic_key": row["semantic_key"],
            "dedupe_key": row["dedupe_key"],
            "description_hash": row["triage_description_hash"],
            "profile_hash": target_hash,
            "model": provider.model,
            "prompt_version": TRIAGE_PROMPT_VERSION,
            "status": "failed",
            "verdict": "",
            "confidence": "",
            "reason": "",
            "result_json": "{}",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "response_id": "",
            "error": "",
            "created_at": now.isoformat(),
        }
        try:
            response = provider.triage(target, _vacancy_payload(row))
        except AIBudgetExceeded as error:
            summary.budget_stopped = True
            summary.errors.append(str(error))
            summary.skipped += len(candidates) - position
            break
        except Exception as error:
            values["error"] = error_label(error)
            repository.save_triage_result(values)
            summary.failed += 1
            summary.errors.append(f"Triage: {error_label(error)}")
            continue
        usage = response.usage
        cost = estimated_cost(usage, input_cost_per_million, output_cost_per_million)
        summary.estimated_cost_usd += cost
        values.update(
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            estimated_cost_usd=cost,
            response_id=str(response.response_id or ""),
        )
        try:
            result = _validated(response.result)
        except Exception as error:
            values["error"] = f"Invalid triage output: {error_label(error)}"
            repository.save_triage_result(values)
            summary.failed += 1
            summary.errors.append(f"Triage: invalid output ({error_label(error)})")
            continue
        values.update(
            status="success",
            verdict=result.verdict,
            confidence=result.confidence,
            reason=result.reason,
            result_json=result.model_dump_json(),
        )
        repository.save_triage_result(values)
        summary.triaged += 1
        summary.verdicts[result.verdict] = summary.verdicts.get(result.verdict, 0) + 1
    summary.estimated_cost_usd = round(summary.estimated_cost_usd, 8)
    return summary


def _hard_violation(row: dict[str, Any]) -> bool:
    reasons = row.get("rejection_reasons") or []
    if isinstance(reasons, str):
        try:
            reasons = json.loads(reasons)
        except ValueError:
            reasons = []
    return is_expired(row) or any(
        isinstance(reason, dict) and reason.get("severity") == "hard" for reason in reasons
    )


def effective_status(row: dict[str, Any], triage: dict[str, Any] | None) -> str:
    """Screening status, overridden by a trusted triage verdict for review rows."""
    status = row["screening_status"]
    if status != "review" or not triage or triage.get("confidence") not in TRUSTED_CONFIDENCE:
        return status
    verdict = triage.get("verdict")
    if verdict == "rejected":
        return "rejected"
    if verdict != "eligible" or _hard_violation(row):
        return status
    data = json.loads(triage.get("result_json") or "{}")
    years = data.get("required_years")
    consistent = (
        data.get("junior_friendly") is True
        and data.get("location_ok") is not False
        and (years is None or years <= MAX_ELIGIBLE_YEARS)
    )
    return "eligible" if consistent else status


def attach_triage(repository, rows: list[dict[str, Any]]) -> None:
    """Add triage_verdict/reason/confidence and effective_status to review rows."""
    latest = repository.latest_triage_by_description(TRIAGE_PROMPT_VERSION)
    for row in rows:
        triage = None
        if row.get("description"):
            triage = latest.get(description_hash(str(row["description"])))
        row["triage_verdict"] = triage["verdict"] if triage else ""
        row["triage_reason"] = triage["reason"] if triage else ""
        row["triage_confidence"] = triage["confidence"] if triage else ""
        row["effective_status"] = effective_status(row, triage)
