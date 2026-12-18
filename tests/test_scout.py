import sys
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import yaml

from job_radar.agents.crew import run_crew
from job_radar.agents.scout import (
    MAX_TOTAL_COMPANIES,
    add_companies,
    austria_relevant,
    default_board_verifier,
    scout_agent,
)
from job_radar.ai.budget import BudgetedProvider
from job_radar.ai.provider import TokenUsage
from job_radar.application_models import ScoutProposals
from job_radar.storage import JobRepository

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)

BOARDS = {
    ("greenhouse", "acme"): ("success", 2),
    ("lever", "nojobs"): ("success", 0),
    ("ashby", "offline"): ("failed", 0),
    ("personio", "beta-at"): ("success", 1),
}


def proposals():
    return ScoutProposals(companies=[
        {"name": "Acme", "ats": "greenhouse", "slugs": ["acme"], "reason": "Python backend"},
        {"name": "No Jobs", "ats": "lever", "slugs": ["nojobs"], "reason": "x"},
        {"name": "Offline", "ats": "ashby", "slugs": ["offline"], "reason": "x"},
        {"name": "Bad", "ats": "recruitee", "slugs": ["Bad Slug!", "../etc"], "reason": "x"},
        {"name": "Boom", "ats": "smartrecruiters", "slugs": ["boom"], "reason": "x"},
        {"name": "Beta", "ats": "personio", "slugs": ["beta", "BETA-AT"], "reason": "x"},
    ])


class ScoutProvider:
    model = "scout-model"

    def __init__(self, result=None, error=None):
        self.result = result or proposals()
        self.error = error
        self.payloads = []

    def propose_companies(self, payload):
        self.payloads.append(payload)
        if self.error:
            raise self.error
        return self.result, TokenUsage(2000, 500, 2500)


class Verifier:
    def __init__(self):
        self.calls = []

    def __call__(self, ats, slug, instance=""):
        self.calls.append((ats, slug))
        if slug == "boom":
            raise ConnectionError("network detail")
        return BOARDS.get((ats, slug), ("empty", 0))


class FakeTelegram:
    def __init__(self):
        self.messages = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append(text)
        return len(self.messages)


def test_scout_accepts_only_live_austrian_boards_and_reports(tmp_path):
    companies = tmp_path / "companies.yaml"
    verifier, telegram = Verifier(), FakeTelegram()
    provider = ScoutProvider()
    with JobRepository(tmp_path / "jobs.db") as repository:
        result = scout_agent(repository, provider, {"email": "me@example.com"},
                             verify_board=verifier, companies_path=companies,
                             telegram=telegram, chat_id="1", now=NOW,
                             input_cost_per_million=1, output_cost_per_million=2)
    assert result.ran and result.proposed == 6
    assert [(c["ats"], c["slug"]) for c in result.accepted] == [
        ("greenhouse", "acme"), ("personio", "beta-at")]
    statuses = {item["name"]: item["status"] for item in result.rejected}
    assert statuses["No Jobs"] == "success" and statuses["Offline"] == "failed"
    assert statuses["Bad"] == "invalid" and statuses["Boom"].startswith("failed (")
    assert "network detail" not in str(result.rejected)
    # Invalid slugs are never sent to the verifier.
    assert all(" " not in slug and "/" not in slug for _, slug in verifier.calls)
    assert result.added == [] and not companies.exists()
    assert result.estimated_cost_usd == pytest.approx(0.003)
    assert "me@example.com" not in str(provider.payloads)
    assert len(telegram.messages) == 1 and "Acme (greenhouse/acme)" in telegram.messages[0]
    assert "--scout-auto-add" in telegram.messages[0]


def test_scout_auto_add_writes_atomically_with_dedupe_and_caps(tmp_path):
    companies = tmp_path / "companies.yaml"
    companies.write_text(yaml.safe_dump({
        "defaults": {"limit": 50},
        "companies": [{"name": "Acme Existing", "ats": "greenhouse", "slug": "acme",
                       "enabled": False}],
    }))
    with JobRepository(tmp_path / "jobs.db") as repository:
        result = scout_agent(repository, ScoutProvider(), None, verify_board=Verifier(),
                             companies_path=companies, auto_add=True, max_new=5, now=NOW)
    data = yaml.safe_load(companies.read_text())
    assert data["defaults"] == {"limit": 50}
    assert data["companies"][0] == {"name": "Acme Existing", "ats": "greenhouse",
                                    "slug": "acme", "enabled": False}
    assert data["companies"][1] == {"name": "Beta", "ats": "personio", "slug": "beta-at",
                                    "enabled": True}
    assert len(data["companies"]) == 2
    assert result.added == ["Beta (personio/beta-at)"]
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".pending")] == []


def test_add_companies_respects_per_run_and_total_caps(tmp_path):
    path = tmp_path / "companies.yaml"
    new = [{"name": f"N{i}", "ats": "lever", "slug": f"n{i}"} for i in range(4)]
    assert add_companies(path, new, max_new=2) == ["N0 (lever/n0)", "N1 (lever/n1)"]
    assert add_companies(path, new, max_new=2) == ["N2 (lever/n2)", "N3 (lever/n3)"]
    assert add_companies(path, new, max_new=2) == []
    full = tmp_path / "full.yaml"
    full.write_text(yaml.safe_dump({"companies": [
        {"name": f"C{i}", "ats": "lever", "slug": f"c{i}", "enabled": True}
        for i in range(MAX_TOTAL_COMPANIES)]}))
    before = full.read_text()
    assert add_companies(full, new, max_new=5) == []
    assert full.read_text() == before


def test_scout_is_weekly_and_skips_without_verifier(tmp_path):
    provider = ScoutProvider()
    with JobRepository(tmp_path / "jobs.db") as repository:
        missing = scout_agent(repository, provider, verify_board=None, now=NOW)
        first = scout_agent(repository, provider, verify_board=Verifier(), now=NOW)
        again = scout_agent(repository, provider, verify_board=Verifier(),
                            now=NOW + timedelta(days=2))
        forced = scout_agent(repository, provider, verify_board=Verifier(),
                             now=NOW + timedelta(days=2), force=True)
        due = scout_agent(repository, provider, verify_board=Verifier(),
                          now=NOW + timedelta(days=8))
    assert not missing.ran and "verifier" in missing.reason
    assert first.ran and not again.ran and again.reason == "not due"
    assert forced.ran and due.ran
    assert len(provider.payloads) == 3


def test_scout_provider_failure_and_budget_are_errors_not_crashes(tmp_path):
    with JobRepository(tmp_path / "jobs.db") as repository:
        failed = scout_agent(repository, ScoutProvider(error=TimeoutError("secret")),
                             verify_board=Verifier(), now=NOW)
        invalid = scout_agent(repository, ScoutProvider(result={"companies": [{"name": "x"}]}),
                              verify_board=Verifier(), now=NOW)
        repository.record_ai_spend({
            "entry_id": "seed", "day": "2026-12-18", "operation": "score", "model": "m",
            "input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 5.0,
            "created_at": NOW.isoformat(),
        })
        guarded = BudgetedProvider(ScoutProvider(), repository, daily_budget_usd=1.0,
                                   clock=lambda: NOW)
        budget = scout_agent(repository, guarded, verify_board=Verifier(), now=NOW)
    assert not failed.ran and failed.errors == ["Scout: TimeoutError"]
    assert not invalid.ran and invalid.errors[0].startswith("Scout: ValidationError")
    assert not budget.ran and budget.reason == "AI budget reached"


def test_austria_relevance_uses_screening_location_terms():
    assert austria_relevant("Wien, Österreich")
    assert austria_relevant("Remote - Austria")
    assert not austria_relevant("Berlin, Germany")
    assert not austria_relevant("")


def test_default_verifier_is_guarded_and_uses_ats_source(monkeypatch):
    monkeypatch.setitem(sys.modules, "job_radar.sources.ats", None)
    assert default_board_verifier() is None

    seen = {}
    ats = types.ModuleType("job_radar.sources.ats")
    companies = types.ModuleType("job_radar.companies")

    def collect_board(client, board, limit):
        seen.update(board=board, limit=limit, client=client)
        jobs = (SimpleNamespace(location="Vienna, Austria"), SimpleNamespace(location="Wien"),
                {"location": "Munich"})
        return SimpleNamespace(status="success", jobs=jobs)

    ats.collect_board = collect_board
    companies.Company = lambda **kwargs: SimpleNamespace(**kwargs)
    monkeypatch.setitem(sys.modules, "job_radar.sources.ats", ats)
    monkeypatch.setitem(sys.modules, "job_radar.companies", companies)
    verify = default_board_verifier(client="fake-client", limit=20)
    assert verify("greenhouse", "acme", "") == ("success", 2)
    assert seen["board"].slug == "acme" and seen["board"].enabled is True
    assert seen["limit"] == 20 and seen["client"] == "fake-client"


def test_crew_agents_fail_independently(tmp_path):
    class Provider(ScoutProvider):
        def advise(self, payload):
            raise RuntimeError("coach broke")

    report = run_crew(tmp_path / "jobs.db", provider=Provider(), profile={"x": 1},
                      verify_board=Verifier(), companies_path=tmp_path / "c.yaml",
                      scout_auto_add=True, output=tmp_path / "out")
    assert report["status"] == "partial"
    assert report["coach"]["ran"] is True and report["coach"]["errors"]
    assert report["scout"]["ran"] is True and len(report["scout"]["added"]) == 2
    assert (tmp_path / "c.yaml").exists()

    class Broken(ScoutProvider):
        def advise(self, payload):
            from job_radar.application_models import CoachAdvice

            return CoachAdvice(summary="ok", suggested_searches=[], skill_gaps=[],
                               next_actions=[]), TokenUsage()

    def exploding(*args):
        raise AssertionError("must be caught per candidate")

    report = run_crew(tmp_path / "other.db", provider=Broken(error=RuntimeError("x")),
                      profile={"x": 1}, verify_board=exploding, output=tmp_path / "out2")
    assert report["coach"]["ran"] is True and report["coach"]["errors"] == []
    assert report["scout"]["errors"] == ["Scout: RuntimeError"]
    no_ai = run_crew(tmp_path / "third.db", output=tmp_path / "out3")
    assert no_ai["scout"] == "disabled (no AI provider)"
