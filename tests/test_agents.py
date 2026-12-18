from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from job_radar.agents.coach import add_searches, coach_agent
from job_radar.agents.crew import run_crew
from job_radar.agents.inbox import classify, inbox_agent, normalize_company
from job_radar.agents.writer import writer_agent
from job_radar.ai.provider import TokenUsage
from job_radar.application_models import CoachAdvice
from job_radar.candidate import load_candidate_profile
from job_radar.matching import score_jobs
from job_radar.models import EmailMessage
from job_radar.storage import JobRepository
from test_matching import FakeProvider, insert_job

PROFILE = load_candidate_profile(Path("candidate_profile.example.yaml"))


class FakeTelegram:
    def __init__(self):
        self.messages = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return len(self.messages)


def email(message_id, sender, subject, text):
    return EmailMessage(
        message_id=message_id, received_at="", sender=sender, subject=subject, text=text, html=""
    )


@pytest.mark.parametrize(
    ("subject", "body", "expected"),
    [
        ("Your application", "Unfortunately we decided to proceed with other candidates.", "rejected"),
        ("Ihre Bewerbung", "Leider müssen wir Ihnen mitteilen, dass wir uns anders entschieden "
         "haben und Sie nicht berücksichtigen können.", "rejected"),
        ("Einladung", "Wir möchten Sie gerne zu einem Vorstellungsgespräch einladen.", "interview"),
        ("Next steps", "We'd like to invite you to a short call. Book via calendly.com/x", "interview"),
        ("Interview", "Unfortunately I have to move our interview, does Friday work?", "interview"),
        ("Bewerbung", "Vielen Dank für Ihre Bewerbung, wir melden uns.", "applied"),
        ("Thank you for applying", "We received your application.", "applied"),
        ("Newsletter", "Read our blog about application security", None),
    ],
)
def test_classify_replies(subject, body, expected):
    assert classify(subject, body) == expected


def test_normalize_company_strips_legal_form():
    assert normalize_company("ACME Software GmbH") == "acme software"
    assert normalize_company("Öbb-Personenverkehr AG") == "öbb personenverkehr"


def test_inbox_updates_matched_application_once_and_notifies(tmp_path):
    repository = JobRepository(tmp_path / "jobs.db")
    telegram = FakeTelegram()
    try:
        job = insert_job(repository, "linkedin", "1", screening_status="eligible",
                         company="Acme Software GmbH")
        other = insert_job(repository, "linkedin", "2", screening_status="eligible",
                           company="Other Corp")
        repository.set_application(job.dedupe_key, "applied", "manual-1")
        messages = [
            email("m1", "Acme Recruiting <jobs@acme-software.at>", "Ihre Bewerbung",
                  "Wir möchten Sie zu einem Kennenlerngespräch einladen."),
            email("m2", "Talent <talent@other.example>", "Application received",
                  "Thank you for your application to Other Corp."),
            email("m3", "Someone <a@unknown.example>", "Interview", "Invite you to an interview"),
            email("m4", "Jobs <jobalerts-noreply@linkedin.com>", "Interview jobs", "interview"),
        ]
        first = inbox_agent(repository, lambda: iter(messages), telegram=telegram, chat_id="1")
        second = inbox_agent(repository, lambda: iter(messages), telegram=telegram, chat_id="1")
        acme = repository.application_for(job.dedupe_key)["state"]
        other_state = repository.application_for(other.dedupe_key)["state"]
    finally:
        repository.close()

    assert acme == "interview"
    assert other_state == "applied"
    assert first.updated == 2 and first.unmatched == 1
    assert second.scanned == 0
    assert len(telegram.messages) == 1
    text = telegram.messages[0][1]
    assert "Acme Software GmbH" in text and "не зіставлено" in text


def test_inbox_never_downgrades_manual_offer(tmp_path):
    repository = JobRepository(tmp_path / "jobs.db")
    try:
        job = insert_job(repository, "linkedin", "1", screening_status="eligible",
                         company="Acme Software GmbH")
        repository.set_application(job.dedupe_key, "offer", "manual-1")
        message = email("m1", "Acme <hr@acme-software.at>", "Bewerbung",
                        "Vielen Dank für Ihre Bewerbung")
        inbox_agent(repository, lambda: iter([message]))
        state = repository.application_for(job.dedupe_key)["state"]
    finally:
        repository.close()
    assert state == "offer"


def test_writer_drafts_and_delivers_each_letter_once(tmp_path):
    repository = JobRepository(tmp_path / "jobs.db")
    provider = FakeProvider(first_draft_words=200)
    telegram = FakeTelegram()
    try:
        insert_job(repository, "linkedin", "1", screening_status="eligible",
                   fetch_status="success", description="Python API role", description_hash_value="h")
        score_jobs(repository, provider, PROFILE, only="eligible")
        first = writer_agent(repository, provider, PROFILE, telegram=telegram, chat_id="1")
        second = writer_agent(repository, provider, PROFILE, telegram=telegram, chat_id="1")
    finally:
        repository.close()

    assert first.selected == 1 and first.delivered == 1
    assert second.selected == 0
    assert provider.draft_calls == 1
    text, markup = telegram.messages[0][1], telegram.messages[0][2]
    assert "Cover letter" in text and "word199" in text
    assert markup["inline_keyboard"][0][0]["callback_data"] == "applyjob:linkedin:1"


class AdviceProvider:
    model = "test-model"

    def advise(self, payload):
        assert "candidate_profile" in payload and "weekly_stats" in payload
        return (
            CoachAdvice(
                summary="Тиждень спокійний.",
                suggested_searches=[{"keywords": "data engineer", "reason": "Python + SQL"}],
                skill_gaps=["Docker"],
                next_actions=["Подай 5 заявок"],
            ),
            TokenUsage(1000, 100, 1100),
        )


def test_coach_runs_weekly_and_adds_searches(tmp_path):
    searches = tmp_path / "searches.yaml"
    searches.write_text(yaml.safe_dump({"searches": [
        {"name": "karriere-python", "url": "https://www.karriere.at/jobs/python/wien"}]}))
    repository = JobRepository(tmp_path / "jobs.db")
    telegram = FakeTelegram()
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    try:
        first = coach_agent(repository, AdviceProvider(), PROFILE, telegram=telegram,
                            chat_id="1", searches_path=searches, auto_add=True, now=now)
        again = coach_agent(repository, AdviceProvider(), PROFILE, telegram=telegram,
                            chat_id="1", searches_path=searches, auto_add=True,
                            now=now + timedelta(days=2))
    finally:
        repository.close()

    assert first.ran and not again.ran
    assert len(first.added_searches) == 2
    names = [item["name"] for item in yaml.safe_load(searches.read_text())["searches"]]
    assert "coach-linkedin-data-engineer" in names
    assert len(telegram.messages) == 1 and "data engineer" in telegram.messages[0][1]


def test_add_searches_respects_enabled_limit(tmp_path):
    path = tmp_path / "s.yaml"
    path.write_text(yaml.safe_dump({"searches": [
        {"name": f"k{i}", "url": f"https://www.karriere.at/jobs/x{i}/wien"} for i in range(7)]}))
    added = add_searches(path, ["data engineer"])
    items = yaml.safe_load(path.read_text())["searches"]
    assert sum(item.get("enabled", True) for item in items) == 8
    assert any("вимкнено" in name for name in added)


def test_crew_isolates_agent_failures(tmp_path):
    def broken():
        raise RuntimeError("invalid_grant")

    report = run_crew(tmp_path / "jobs.db", fetch_replies=broken, output=tmp_path / "out")
    assert report["status"] == "partial"
    assert any("reauthorize Gmail" in error for error in report["errors"])
    assert report["coach"]["ran"] is True
    assert (tmp_path / "out" / "crew-report.json").exists()
