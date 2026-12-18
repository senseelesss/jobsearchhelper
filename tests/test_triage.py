import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from job_radar.agents.triage import (
    attach_triage,
    effective_status,
    run_triage,
    triage_candidates,
    triage_profile,
)
from job_radar.ai.budget import AIBudgetExceeded, BudgetedProvider, budget_day
from job_radar.ai.provider import ScoreProviderResult, TokenUsage, TriageProviderResult
from job_radar.application_models import JobScore, TriageResult
from job_radar.daily import daily_cycle, review_rows
from job_radar.matching import score_jobs
from job_radar.searches import validate_search_url
from job_radar.sources.base import CollectionBatch, SourceVacancy
from job_radar.storage import JobRepository
from test_matching import FakeProvider, insert_job

NOW = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)


def verdict(value="eligible", confidence="high", **overrides):
    data = {
        "junior_friendly": True,
        "required_years": None,
        "german_required": "nice",
        "hours": "student",
        "location_ok": True,
        "verdict": value,
        "reason": "Working student role in Vienna, Python scripting, no seniority demand.",
        "confidence": confidence,
    }
    data.update(overrides)
    return TriageResult(**data)


class TriageProvider:
    model = "triage-model"

    def __init__(self, result=None, error=None):
        self.result = result if result is not None else verdict()
        self.error = error
        self.calls = []

    def triage(self, target_profile, vacancy):
        self.calls.append((target_profile, vacancy))
        if self.error:
            raise self.error
        return TriageProviderResult(self.result, TokenUsage(1000, 200, 1200), "resp_triage")


def review_job(repository, job_id, description="Python scripts for campaign data, students welcome."):
    return insert_job(
        repository, "karriere", job_id, screening_status="review", fetch_status="success",
        description=description + f" #{job_id}", description_hash_value=f"h{job_id}",
        company=f"Company {job_id}",
    )


def test_only_review_rows_with_full_description_are_candidates(tmp_path):
    with JobRepository(tmp_path / "jobs.db") as repository:
        review_job(repository, "1")
        insert_job(repository, "karriere", "2", screening_status="eligible",
                   fetch_status="success", description="Eligible text", company="B")
        insert_job(repository, "karriere", "3", screening_status="rejected",
                   fetch_status="success", description="Rejected text", company="C")
        insert_job(repository, "karriere", "4", screening_status="review",
                   fetch_status="snippet_only", company="D")
        insert_job(repository, "karriere", "5", screening_status="review",
                   fetch_status="success", description="Gone", fetch_error="expired listing",
                   company="E")
        # A review duplicate of an eligible listing is already eligible as a group.
        insert_job(repository, "linkedin", "2", screening_status="review",
                   fetch_status="success", description="Duplicate text", company="B")
        keys = [row["dedupe_key"] for row in triage_candidates(repository)]
    assert keys == ["karriere:1"]


def test_triage_result_is_cached_and_payload_is_private(tmp_path):
    provider = TriageProvider()
    profile = {"name": "Private Person", "email": "me@example.com", "phone": "+43",
               "location": "Vienna, Austria", "target_roles": ["Junior Backend Developer"],
               "experience": ["secret employer"]}
    with JobRepository(tmp_path / "jobs.db") as repository:
        review_job(repository, "1")
        first = run_triage(repository, provider, profile, limit=5, now=NOW,
                           input_cost_per_million=1, output_cost_per_million=2)
        second = run_triage(repository, provider, profile, limit=5, now=NOW)
        stored = repository.triage_results()
    assert (first.triaged, first.cached, second.triaged, second.cached) == (1, 0, 0, 1)
    assert len(provider.calls) == 1
    assert first.estimated_cost_usd == pytest.approx(0.0014)
    target, vacancy = provider.calls[0]
    sent = json.dumps(provider.calls[0])
    assert "Private Person" not in sent and "me@example.com" not in sent
    assert "secret employer" not in sent
    assert target["target_roles"] == ["Junior Backend Developer"]
    assert set(vacancy) == {"title", "company", "location", "description"}
    assert stored[0]["status"] == "success" and stored[0]["verdict"] == "eligible"
    assert stored[0]["estimated_cost_usd"] == pytest.approx(0.0014)


def test_cache_key_changes_with_profile_summary(tmp_path):
    provider = TriageProvider()
    with JobRepository(tmp_path / "jobs.db") as repository:
        review_job(repository, "1")
        run_triage(repository, provider, {}, limit=5, now=NOW)
        # Experience is not part of the triage summary; target roles are.
        run_triage(repository, provider, {"experience": ["x"]}, limit=5, now=NOW)
        run_triage(repository, provider, {"target_roles": ["Data Engineer"]}, limit=5, now=NOW)
    assert len(provider.calls) == 2
    assert triage_profile({"target_roles": ["Data Engineer"]})["target_roles"] == ["Data Engineer"]


def test_call_limit_and_cost_cap(tmp_path):
    with JobRepository(tmp_path / "jobs.db") as repository:
        for index in range(4):
            review_job(repository, str(index))
        limited = run_triage(repository, TriageProvider(), {}, limit=2, now=NOW)
    assert (limited.triaged, limited.skipped) == (2, 2)

    provider = TriageProvider()
    with JobRepository(tmp_path / "capped.db") as repository:
        for index in range(4):
            review_job(repository, str(index))
        # 1000 input tokens at $1/M = $0.001 per call; the cap stops after the second call.
        capped = run_triage(repository, provider, {}, limit=10, max_cost_usd=0.0015,
                            input_cost_per_million=1, now=NOW)
    assert (capped.triaged, capped.skipped) == (2, 2)
    assert len(provider.calls) == 2


@pytest.mark.parametrize(
    "provider",
    [
        TriageProvider(result="{not json"),
        TriageProvider(result={"verdict": "eligible"}),
        TriageProvider(result={**verdict().model_dump(), "required_years": 99}),
        TriageProvider(error=TimeoutError("provider down")),
    ],
    ids=["invalid-json", "schema-invalid", "out-of-range", "provider-exception"],
)
def test_failure_keeps_review_and_cools_down(tmp_path, provider):
    with JobRepository(tmp_path / "jobs.db") as repository:
        review_job(repository, "1")
        first = run_triage(repository, provider, {}, limit=5, now=NOW)
        rows = review_rows(repository)
        again = run_triage(repository, provider, {}, limit=5, now=NOW + timedelta(hours=23))
        later = run_triage(repository, provider, {}, limit=5, now=NOW + timedelta(hours=25))
        stored = repository.triage_results()
    assert first.failed == 1 and first.status == "partial" and first.errors
    assert rows[0]["screening_status"] == "review"
    assert rows[0]["effective_status"] == "review" and rows[0]["triage_verdict"] == ""
    assert again.cooldown == 1 and len(provider.calls) == 2
    assert later.failed == 1
    assert stored[0]["status"] == "failed" and stored[0]["attempts"] == 2
    assert "provider down" not in stored[0]["error"]


def test_retry_after_cooldown_can_succeed(tmp_path):
    broken = TriageProvider(error=RuntimeError("x"))
    with JobRepository(tmp_path / "jobs.db") as repository:
        review_job(repository, "1")
        run_triage(repository, broken, {}, limit=5, now=NOW)
        fixed = TriageProvider()
        result = run_triage(repository, fixed, {}, limit=5, now=NOW + timedelta(days=2))
        rows = review_rows(repository)
    assert result.triaged == 1
    assert rows[0]["effective_status"] == "eligible"


def _row(status="review", reasons=(), **extra):
    return {"screening_status": status, "rejection_reasons": list(reasons), "fetch_status": "success",
            "fetch_error": "", "http_status": 200, **extra}


def _triage(result):
    return {"verdict": result.verdict, "confidence": result.confidence,
            "result_json": result.model_dump_json()}


def test_effective_status_never_overrides_hard_rules():
    eligible = _triage(verdict())
    assert effective_status(_row(), eligible) == "eligible"
    assert effective_status(_row(status="rejected", reasons=[{"code": "seniority",
                            "severity": "hard"}]), eligible) == "rejected"
    assert effective_status(_row(reasons=[{"code": "seniority", "severity": "hard"}]),
                            eligible) == "review"
    assert effective_status(_row(fetch_error="expired listing"), eligible) == "review"
    assert effective_status(_row(http_status=410), eligible) == "review"
    # Low confidence and internally inconsistent answers do not promote.
    assert effective_status(_row(), _triage(verdict(confidence="low"))) == "review"
    assert effective_status(_row(), _triage(verdict(required_years=5))) == "review"
    assert effective_status(_row(), _triage(verdict(junior_friendly=False))) == "review"
    assert effective_status(_row(), _triage(verdict(location_ok=False))) == "review"
    assert effective_status(_row(), _triage(verdict("rejected", "medium"))) == "rejected"
    assert effective_status(_row(status="eligible"), _triage(verdict("rejected"))) == "eligible"


def test_review_rows_expose_triage_and_effective_status(tmp_path):
    with JobRepository(tmp_path / "jobs.db") as repository:
        review_job(repository, "1")
        review_job(repository, "2", description="Sales role requiring native German.")
        rejecting = TriageProvider(result=verdict("rejected", "high", reason="Sales role."))
        run_triage(repository, TriageProvider(), {}, limit=1, now=NOW)
        run_triage(repository, rejecting, {}, limit=1, now=NOW)
        rows = {row["dedupe_key"]: row for row in review_rows(repository)}
        unchanged = [dict(row) for row in repository.all()]
    assert rows["karriere:1"]["triage_verdict"] == "eligible"
    assert rows["karriere:1"]["effective_status"] == "eligible"
    assert rows["karriere:1"]["triage_reason"].startswith("Working student")
    assert rows["karriere:2"]["effective_status"] == "rejected"
    assert rows["karriere:2"]["triage_reason"] == "Sales role."
    # Screening status in the jobs table is never rewritten by triage.
    assert {row["screening_status"] for row in unchanged} == {"review"}


def test_attach_triage_ignores_changed_description(tmp_path):
    with JobRepository(tmp_path / "jobs.db") as repository:
        review_job(repository, "1")
        run_triage(repository, TriageProvider(), {}, limit=1, now=NOW)
        rows = [dict(row) for row in repository.all()]
        rows[0]["description"] = "A different description after refresh"
        attach_triage(repository, rows)
    assert rows[0]["triage_verdict"] == "" and rows[0]["effective_status"] == "review"


def test_daily_budget_guard_stops_triage_and_scoring(tmp_path):
    provider = TriageProvider()
    with JobRepository(tmp_path / "jobs.db") as repository:
        for index in range(3):
            review_job(repository, str(index))
        guarded = BudgetedProvider(provider, repository, daily_budget_usd=0.0015,
                                   input_cost_per_million=1)
        summary = run_triage(repository, guarded, {}, limit=10, now=NOW)
        spent = repository.ai_spend_for_day(budget_day())
        failed_rows = [row for row in repository.triage_results() if row["status"] == "failed"]

        scorer = FakeProvider()
        insert_job(repository, "linkedin", "9", screening_status="eligible",
                   fetch_status="success", description="Python", description_hash_value="x")
        score = score_jobs(repository, BudgetedProvider(scorer, repository, daily_budget_usd=0.0015),
                           {}, only="eligible")
        failed_scores = [row for row in repository.latest_job_scores()
                         if row["score_status"] == "failed"]
    assert len(provider.calls) == 2 and summary.budget_stopped and summary.skipped == 1
    assert spent == pytest.approx(0.002)
    assert failed_rows == []
    assert scorer.score_calls == 0 and score.skipped == 1 and failed_scores == []


def test_budget_wrapper_records_spend_and_delegates(tmp_path):
    with JobRepository(tmp_path / "jobs.db") as repository:
        unlimited = BudgetedProvider(FakeProvider(), repository, input_cost_per_million=1,
                                     output_cost_per_million=1)
        for _ in range(3):
            unlimited.score({}, {}, False)
        assert unlimited.model == "test-model"
        assert not hasattr(unlimited, "advise")
        assert repository.ai_spend_for_day(budget_day()) == pytest.approx(0.0045)
        blocked = BudgetedProvider(FakeProvider(), repository, daily_budget_usd=0.004)
        with pytest.raises(AIBudgetExceeded):
            blocked.score({}, {}, False)
        assert blocked.remaining_usd() == 0


def test_daily_triage_stage_promotes_review_into_scoring_and_digest(tmp_path):
    class Provider(TriageProvider):
        def __init__(self):
            super().__init__()
            self.scored = []

        def score(self, profile, vacancy, provisional):
            self.scored.append(vacancy["dedupe_key"])
            return ScoreProviderResult(
                JobScore(match_score=78, score_confidence="high", provisional=provisional,
                         recommendation="apply", matching_strengths=["Python"],
                         missing_requirements=[], risk_flags=[], role_summary="Student role"),
                TokenUsage(100, 50, 150),
            )

    class Telegram:
        def __init__(self):
            self.messages = []

        def send_message(self, chat_id, text, reply_markup=None):
            self.messages.append(text)
            return 1

    item = SourceVacancy(
        "karriere", "777", "Werkstudent Marketing", "Example GmbH", "Wien",
        "", "https://www.karriere.at/jobs/777", "2026-12-18T08:00:00+00:00",
        "karriere-test", description_kind="full",
        description="Werkstudent (20h) supporting campaign data with Python scripts.",
        fetch_status="success", description_confidence="high",
    )
    search = validate_search_url("https://www.karriere.at/jobs/python/wien", "karriere")
    provider, telegram = Provider(), Telegram()
    report = daily_cycle(
        tmp_path / "jobs.db", [search], lambda url: CollectionBatch("success", url, jobs=(item,)),
        provider=provider, profile={}, score_limit=2, triage_limit=3, telegram=telegram,
        chat_id="1", output=tmp_path / "out", input_cost_per_million=1,
    )
    vacancies = json.loads((tmp_path / "out/vacancies.json").read_text())
    with JobRepository(tmp_path / "jobs.db") as repository:
        stages = {row[0]: row[1] for row in repository.connection.execute(
            "SELECT stage, status FROM run_stage_history")}
        spend = repository.ai_spend_for_day(budget_day())
    assert report["status"] == "success", report["errors"]
    assert report["triage"]["triaged"] == 1 and report["triage"]["verdicts"] == {"eligible": 1}
    assert stages["triage"] == "success"
    assert provider.scored == ["karriere:777"]
    assert vacancies[0]["screening_status"] == "review"
    assert vacancies[0]["triage_verdict"] == "eligible"
    assert vacancies[0]["effective_status"] == "eligible"
    assert report["shortlisted"] == 1
    assert "AI triage: eligible" in telegram.messages[0]
    assert report["estimated_cost_usd"] == pytest.approx(0.0011)
    assert spend == pytest.approx(0.0011)
    assert Path(tmp_path / "out/vacancies.xlsx").exists()


def test_daily_triage_without_provider_is_reported(tmp_path):
    report = daily_cycle(tmp_path / "jobs.db", [], lambda url: None, triage_limit=2,
                         output=tmp_path / "out")
    assert report["triage"]["status"] == "unavailable"
    assert any(error.startswith("Triage unavailable") for error in report["errors"])
    off = daily_cycle(tmp_path / "jobs.db", [], lambda url: None, output=tmp_path / "out")
    assert off["triage"]["status"] == "disabled" and off["status"] == "success"


def test_daily_stops_all_ai_stages_when_daily_budget_is_spent(tmp_path):
    class Provider(TriageProvider):
        def score(self, *args):
            raise AssertionError("scoring must not run over budget")

    item = SourceVacancy(
        "karriere", "778", "Werkstudent Marketing", "Example GmbH", "Wien", "",
        "https://www.karriere.at/jobs/778", "2026-12-18T08:00:00+00:00", "karriere-test",
        description="Werkstudent role with Python.", fetch_status="success",
        description_confidence="high",
    )
    with JobRepository(tmp_path / "jobs.db") as repository:
        repository.record_ai_spend({
            "entry_id": "earlier-run", "day": budget_day(), "operation": "score", "model": "m",
            "input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.5,
            "created_at": NOW.isoformat(),
        })
    search = validate_search_url("https://www.karriere.at/jobs/python/wien", "karriere")
    provider = Provider()
    report = daily_cycle(
        tmp_path / "jobs.db", [search], lambda url: CollectionBatch("success", url, jobs=(item,)),
        provider=provider, profile={}, score_limit=2, triage_limit=2, ai_daily_budget_usd=0.5,
        output=tmp_path / "out",
    )
    assert provider.calls == []
    assert report["triage"]["budget_stopped"] is True
    assert any("AI daily budget reached" in error for error in report["errors"])
