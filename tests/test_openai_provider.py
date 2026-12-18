from types import SimpleNamespace

from job_radar.ai.openai_provider import OpenAIProvider
from job_radar.application_models import ApplicationDraftContent, JobScore


def score() -> JobScore:
    return JobScore(
        match_score=82,
        score_confidence="high",
        provisional=False,
        recommendation="apply",
        matching_strengths=["Python"],
        missing_requirements=[],
        risk_flags=[],
        role_summary="Backend role.",
    )


class FakeResponses:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def parse(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append(kwargs)
        text_format = kwargs["text_format"]
        if text_format is JobScore:
            output = score()
        else:
            output = ApplicationDraftContent(
                cover_letter_language="en",
                cover_letter="Application text",
                recruiter_message="Recruiter text",
            )
        return SimpleNamespace(
            id="resp_123",
            output_parsed=output,
            usage=SimpleNamespace(
                input_tokens=321,
                output_tokens=123,
                total_tokens=444,
            ),
        )


def vacancy() -> dict[str, object]:
    return {
        "title": "Junior Backend Engineer",
        "company": "Example GmbH",
        "location": "Vienna, Austria",
        "description": "Python backend role.",
        "description_language": "en",
        "description_confidence": "high",
        "fetch_status": "success",
        "screening_status": "eligible",
    }


def test_openai_provider_separates_score_and_draft_responses() -> None:
    responses = FakeResponses()
    client = SimpleNamespace(responses=responses)
    provider = OpenAIProvider(
        api_key="test-key",
        model="test-model",
        client=client,
    )

    score_result = provider.score({"name": "Candidate"}, vacancy(), False)
    draft_result = provider.draft(
        {"name": "Candidate"}, vacancy(), score_result.score
    )
    rewrite_result = provider.rewrite_draft(
        {"name": "Candidate"},
        vacancy(),
        score_result.score,
        draft_result.draft,
    )

    assert responses.calls[0]["text_format"] is JobScore
    assert responses.calls[1]["text_format"] is ApplicationDraftContent
    assert responses.calls[2]["text_format"] is ApplicationDraftContent
    assert score_result.score.match_score == 82
    assert draft_result.draft.cover_letter == "Application text"
    assert rewrite_result.usage.total_tokens == 444
    assert responses.calls[0]["store"] is False
    assert responses.calls[0]["max_output_tokens"] == 1200


def test_oversize_ai_input_is_rejected_before_request():
    import pytest
    responses = FakeResponses()
    provider = OpenAIProvider("test-key", "test-model", client=SimpleNamespace(responses=responses),
                              max_input_bytes=1024)
    with pytest.raises(ValueError, match="byte limit"):
        provider.score({"facts": "x" * 2000}, vacancy(), False)
    assert responses.calls == []


def test_openai_provider_accepts_gateway_base_url() -> None:
    gateway = OpenAIProvider("test-key", "openai/gpt-test", base_url="https://gateway.example/v1")
    default = OpenAIProvider("test-key", "gpt-test")
    assert str(gateway.client.base_url).rstrip("/") == "https://gateway.example/v1"
    assert "api.openai.com" in str(default.client.base_url)


def test_openai_provider_triage_and_scout_use_structured_formats() -> None:
    from job_radar.ai.prompts import SCOUT_SYSTEM_PROMPT, TRIAGE_SYSTEM_PROMPT
    from job_radar.application_models import ScoutProposals, TriageResult

    outputs = {
        TriageResult: TriageResult(
            junior_friendly=True, required_years=None, german_required="none",
            hours="student", location_ok=True, verdict="eligible", reason="Fits.",
            confidence="high",
        ),
        ScoutProposals: ScoutProposals(companies=[]),
    }

    class Responses:
        calls: list = []

        def parse(self, **kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(
                id="resp_1", output_parsed=outputs[kwargs["text_format"]],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )

    responses = Responses()
    provider = OpenAIProvider("k", "m", client=SimpleNamespace(responses=responses))
    triage = provider.triage({"location": "Vienna"}, {"title": "Werkstudent"})
    proposals, usage = provider.propose_companies({"max_companies": 3})
    assert triage.result.verdict == "eligible" and triage.usage.total_tokens == 15
    assert proposals.companies == [] and usage.input_tokens == 10
    assert responses.calls[0]["input"][0]["content"] == TRIAGE_SYSTEM_PROMPT
    assert responses.calls[1]["input"][0]["content"] == SCOUT_SYSTEM_PROMPT
    assert all(call["store"] is False for call in responses.calls)


def test_settings_read_gateway_url_and_optional_budget(monkeypatch, tmp_path) -> None:
    import pytest

    from job_radar.config import Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AI_DAILY_BUDGET_USD", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    defaults = Settings.from_env()
    assert defaults.openai_base_url == "" and defaults.ai_daily_budget_usd is None
    monkeypatch.setenv("OPENAI_BASE_URL", "https://ai-gateway.vercel.sh/v1")
    monkeypatch.setenv("AI_DAILY_BUDGET_USD", "0.25")
    configured = Settings.from_env()
    assert configured.openai_base_url == "https://ai-gateway.vercel.sh/v1"
    assert configured.ai_daily_budget_usd == 0.25
    monkeypatch.setenv("AI_DAILY_BUDGET_USD", "-1")
    with pytest.raises(ValueError):
        Settings.from_env()
