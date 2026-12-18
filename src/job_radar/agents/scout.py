"""Scout agent (M4): weekly proposals of new company ATS boards for the watchlist.

The model suggests Vienna/Austria tech employers with a guessed ATS and slug
candidates. Every candidate is verified deterministically through an injected
``verify_board(ats, slug, instance) -> (status, austria_relevant_count)``; only
boards with status ``success`` and at least one Austria-relevant posting are
accepted. With ``auto_add`` accepted boards are appended to the companies YAML
(atomic write, existing entries kept, per-run and total caps, dedupe by
ats+slug); otherwise they are only reported (crew-report.json + Telegram).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from job_radar.agents.outbox import chat_hash, ensure_schema, last_seen_at, mark_seen, send_once
from job_radar.ai.budget import AIBudgetExceeded, estimated_cost
from job_radar.errors import error_label

ALLOWED_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "personio")
SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
MAX_TOTAL_COMPANIES = 100
DEFAULT_MAX_NEW = 5
DEFAULT_MAX_PROPOSALS = 10
MAX_SLUGS_PER_COMPANY = 3

BoardVerifier = Callable[[str, str, str], tuple[str, int]]


@dataclass
class ScoutResult:
    ran: bool = False
    reason: str = ""
    proposed: int = 0
    accepted: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    notified: bool = False
    errors: list[str] = field(default_factory=list)


def _location_terms() -> tuple[list[str], list[str]]:
    from job_radar.models import normalize_semantic_text
    from job_radar.screening import load_rules

    rules = load_rules()
    local = [normalize_semantic_text(term) for term in rules["vienna_terms"]]
    country = [normalize_semantic_text(term) for term in rules["austria_terms"]]
    return local, country


def austria_relevant(location: str) -> bool:
    """True when a posting location explicitly names Vienna or Austria."""
    from job_radar.models import normalize_semantic_text

    value = normalize_semantic_text(location or "")
    local, country = _location_terms()
    return any(re.search(rf"\b{re.escape(term)}\b", value) for term in local + country)


def default_board_verifier(client: Any = None, limit: int = 50) -> BoardVerifier:
    """Verifier backed by the deterministic ATS connectors."""
    from job_radar.companies import Company
    from job_radar.sources import ats as ats_source

    def verify(ats: str, slug: str, instance: str = "") -> tuple[str, int]:
        from job_radar.http import HttpClient

        board = Company(name=slug, ats=ats, slug=slug, enabled=True, instance=instance)
        batch = ats_source.collect_board(client or HttpClient(15, 1, 1), board, limit=limit)
        count = sum(austria_relevant(job.location) for job in batch.jobs)
        return batch.status, count

    return verify


def load_company_entries(path: Path | None, repository=None) -> tuple[dict, list[dict]]:
    """Watchlist entries from the file, or from the database config when path is None."""
    import yaml

    if path is None:
        data = repository.config_value("companies") if repository is not None else None
    else:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
    data = data if isinstance(data, dict) else {}
    items = [item for item in data.get("companies") or [] if isinstance(item, dict)]
    return data, items


def _identity(ats: str, slug: str) -> tuple[str, str]:
    return str(ats).strip().lower(), str(slug).strip().lower()


def add_companies(
    path: Path | None,
    companies: list[dict],
    *,
    max_new: int = DEFAULT_MAX_NEW,
    total_cap: int = MAX_TOTAL_COMPANIES,
    repository=None,
) -> list[str]:
    """Append verified boards atomically; keep existing entries; return added labels.

    ``path=None`` updates the database ``companies`` config instead of a file.
    """
    import yaml

    data, items = load_company_entries(path, repository)
    known = {_identity(item.get("ats", ""), item.get("slug", "")) for item in items}
    added: list[str] = []
    for company in companies:
        if len(added) >= max_new or len(items) >= total_cap:
            break
        identity = _identity(company["ats"], company["slug"])
        if identity in known:
            continue
        entry = {
            "name": company["name"],
            "ats": identity[0],
            "slug": identity[1],
            "enabled": True,
        }
        if company.get("instance"):
            entry["instance"] = company["instance"]
        items.append(entry)
        known.add(identity)
        added.append(f"{company['name']} ({identity[0]}/{identity[1]})")
    if not added:
        return added
    data["companies"] = items
    if path is None:
        from job_radar.companies import parse_companies

        parse_companies(data, include_disabled=True)
        repository.set_config("companies", json.dumps(data, ensure_ascii=False, sort_keys=True))
        return added
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".pending"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False)
        _validate_companies_file(Path(temporary))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return added


def _validate_companies_file(path: Path) -> None:
    # Use the watchlist loader when the companies module provides one.
    try:
        from job_radar import companies as companies_module
    except ImportError:
        return
    loader = getattr(companies_module, "load_companies", None)
    if loader is not None:
        loader(path)


def _clean_slugs(slugs: list[str]) -> list[str]:
    cleaned = []
    for slug in slugs:
        value = str(slug).strip().lower()
        if SLUG_PATTERN.match(value) and value not in cleaned:
            cleaned.append(value)
    return cleaned[:MAX_SLUGS_PER_COMPANY]


def _target_summary(profile: dict | None) -> dict:
    from job_radar.agents.triage import TARGET_PROFILE

    summary = {key: TARGET_PROFILE[key] for key in ("location", "seniority", "focus")}
    roles = [str(item)[:80] for item in (profile or {}).get("target_roles") or [] if isinstance(item, str)]
    if roles:
        summary["target_roles"] = roles[:8]
    return summary


def verify_candidates(
    proposals,
    verify_board: BoardVerifier,
    existing: set[tuple[str, str]],
    max_proposals: int = DEFAULT_MAX_PROPOSALS,
) -> tuple[list[dict], list[dict]]:
    accepted: list[dict] = []
    rejected: list[dict] = []
    for candidate in list(proposals)[:max_proposals]:
        name = " ".join(str(candidate.name).split())[:100]
        ats = str(candidate.ats).strip().lower()
        slugs = _clean_slugs(candidate.slugs)
        record = {"name": name, "ats": ats, "slugs": slugs, "status": "invalid", "austria_jobs": 0}
        if not name or ats not in ALLOWED_ATS or not slugs:
            rejected.append(record)
            continue
        if any((ats, slug) in existing for slug in slugs):
            rejected.append({**record, "status": "already_listed"})
            continue
        for slug in slugs:
            try:
                status, count = verify_board(ats, slug, "")
            except Exception as error:
                status, count = f"failed ({error_label(error)})", 0
            record.update(slug=slug, status=str(status), austria_jobs=int(count or 0))
            if status == "success" and record["austria_jobs"] >= 1:
                break
        if record["status"] == "success" and record["austria_jobs"] >= 1:
            existing.add((ats, record["slug"]))
            accepted.append(
                {"name": name, "ats": ats, "slug": record["slug"],
                 "austria_jobs": record["austria_jobs"], "reason": str(candidate.reason)[:160]}
            )
        else:
            rejected.append(record)
    return accepted, rejected


def scout_agent(
    repository,
    provider=None,
    profile=None,
    *,
    verify_board: BoardVerifier | None = None,
    companies_path: Path | None = None,
    telegram=None,
    chat_id="",
    auto_add=False,
    max_new=DEFAULT_MAX_NEW,
    max_proposals=DEFAULT_MAX_PROPOSALS,
    every_days=7,
    force=False,
    input_cost_per_million=0,
    output_cost_per_million=0,
    now=None,
) -> ScoutResult:
    ensure_schema(repository)
    result = ScoutResult()
    now = now or datetime.now(timezone.utc)
    previous = last_seen_at(repository, "scout")
    if not force and previous and datetime.fromisoformat(previous) > now - timedelta(days=every_days):
        result.reason = "not due"
        return result
    if provider is None or not hasattr(provider, "propose_companies"):
        result.reason = "no AI provider"
        return result
    if verify_board is None:
        result.reason = "no board verifier (ATS source unavailable)"
        return result
    # No file path: the watchlist lives in the database config (Vercel/Postgres).
    _, items = load_company_entries(companies_path, repository)
    existing = {_identity(item.get("ats", ""), item.get("slug", "")) for item in items}
    payload = {
        "target": _target_summary(profile),
        "allowed_ats": list(ALLOWED_ATS),
        "existing_companies": sorted({str(item.get("name", ""))[:80] for item in items})[:100],
        "max_companies": max_proposals,
    }
    try:
        from job_radar.application_models import ScoutProposals

        proposals, usage = provider.propose_companies(payload)
        if not isinstance(proposals, ScoutProposals):
            proposals = ScoutProposals.model_validate(proposals)
    except AIBudgetExceeded as error:
        result.reason = "AI budget reached"
        result.errors.append(f"Scout: {error}")
        return result
    except Exception as error:
        result.reason = "provider failed"
        result.errors.append(f"Scout: {error_label(error)}")
        return result
    result.ran = True
    result.estimated_cost_usd = estimated_cost(usage, input_cost_per_million, output_cost_per_million)
    companies = list(getattr(proposals, "companies", []) or [])
    result.proposed = len(companies)
    result.accepted, result.rejected = verify_candidates(
        companies, verify_board, existing, max_proposals
    )
    if auto_add and result.accepted:
        try:
            result.added = add_companies(
                companies_path, result.accepted, max_new=max_new, total_cap=MAX_TOTAL_COMPANIES,
                repository=repository,
            )
        except Exception as error:
            result.errors.append(f"Scout: companies file not updated ({error_label(error)})")
    week = now.strftime("%G-W%V")
    mark_seen(repository, "scout", week, f"{len(result.accepted)} verified")
    if result.accepted:
        lines = [
            "🔭 Scout · нові компанії для watchlist",
            f"Запропоновано: {result.proposed} · підтверджено через ATS API: {len(result.accepted)}",
        ]
        added = set(result.added)
        for company in result.accepted:
            label = f"{company['name']} ({company['ats']}/{company['slug']})"
            lines.append(
                f"• {label} — вакансій в Австрії: {company['austria_jobs']}"
                + (" · додано" if label in added else "")
            )
        if not auto_add:
            lines += ["", "Додати автоматично: job-radar crew --scout-now --scout-auto-add"]
        status = send_once(
            repository, telegram, chat_id, f"scout:{week}:{chat_hash(chat_id)}", "\n".join(lines)
        )
        result.notified = status == "sent"
        if status in {"failed", "unknown"}:
            result.errors.append(f"Scout: Telegram delivery {status}")
    return result
