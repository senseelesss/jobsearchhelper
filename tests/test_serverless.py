"""M5/M6: Vercel app, resumable stages, leases, webhook, health, alerts, export links.

Everything runs against fakes: no network calls to job sites, Telegram, Gmail or AI.
"""

import gzip
import json
import tomllib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from job_radar.ai.provider import ScoreProviderResult, TokenUsage
from job_radar.application_models import JobScore
from job_radar.config import Settings
from job_radar.locks import RunAlreadyActiveError, pipeline_lock
from job_radar.signing import export_link, sign, signing_key
from job_radar.sources.base import CollectionBatch, SourceVacancy
from job_radar.stages import StageDeps, StageOptions, run_stage, run_window
from job_radar.storage import SCHEMA_VERSION, JobRepository
from job_radar.web import create_app

ROOT = Path(__file__).resolve().parent.parent
SECRET = "cron-secret-0123456789"
HOOK = "hook-secret-0123456789"
CHAT = "4242"
AUTH = {"Authorization": f"Bearer {SECRET}"}
# 06:00 in Vienna (UTC+1 in December): the morning window.
MORNING = datetime(2026, 12, 18, 5, 0, tzinfo=timezone.utc)
SEARCHES = {
    "searches": [
        {"name": "python-vienna",
         "url": "https://www.linkedin.com/jobs/search/?keywords=python&location=Vienna"},
    ]
}
PROFILE = {
    "location": "Vienna",
    "experience": ["Python automation projects"],
    "education": ["BSc Computer Science (in progress)"],
}


class Clock:
    def __init__(self, now=MORNING):
        self.ticks = 0.0
        self.moment = now

    def monotonic(self):
        return self.ticks

    def now(self):
        return self.moment


class Telegram:
    def __init__(self):
        self.messages = []
        self.documents = []
        self.answers = []
        self.edits = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return len(self.messages)

    def send_document(self, chat_id, filename, content, caption=""):
        self.documents.append((chat_id, filename, content, caption))
        return 1000 + len(self.documents)

    def answer_callback(self, callback_query_id, text=""):
        self.answers.append((callback_query_id, text))

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self.edits.append((message_id, text))


class Provider:
    model = "test-model"

    def __init__(self):
        self.calls = 0

    def score(self, profile, vacancy, provisional):
        self.calls += 1
        return ScoreProviderResult(
            JobScore(
                match_score=82, score_confidence="high", provisional=provisional,
                recommendation="apply", matching_strengths=["Python"],
                missing_requirements=[], risk_flags=[], role_summary="Python APIs",
            ),
            TokenUsage(1000, 500, 1500),
            "synthetic",
        )


def vacancy(index, source="linkedin", search_url=""):
    return SourceVacancy(
        source, str(index), f"Junior Python Developer {index}", "Example GmbH",
        "Vienna, Austria", "Python APIs", f"https://www.linkedin.com/jobs/view/{index}/",
        "2026-12-18T05:00:00+00:00", "linkedin-public-search-v1", search_url=search_url,
    )


class Collector:
    """Fake HTTP transport: every source costs ``seconds`` on the fake clock."""

    def __init__(self, clock, seconds=10.0, fail=()):
        self.clock = clock
        self.seconds = seconds
        self.fail = set(fail)
        self.calls = []

    def __call__(self, source, max_seconds):
        self.calls.append(source.name)
        self.clock.ticks += self.seconds
        if source.name in self.fail:
            return CollectionBatch("failed", source.url, error="HTTP 500")
        index = len(self.calls)
        return CollectionBatch("success", source.url, jobs=(vacancy(index),))


class Harness:
    def __init__(self, tmp_path, **settings_changes):
        self.tmp_path = tmp_path
        self.clock = Clock()
        self.telegram = Telegram()
        self.collector = Collector(self.clock)
        self.provider = Provider()
        self.emails = None
        self.settings = replace(
            Settings(
                database_path=tmp_path / "jobs.db",
                credentials_path=tmp_path / "missing-credentials.json",
                token_path=tmp_path / "missing-token.json",
                candidate_profile_path=tmp_path / "missing-profile.yaml",
                telegram_bot_token="bot-token",
                telegram_chat_id=CHAT,
                cron_secret=SECRET,
                telegram_webhook_secret=HOOK,
                public_base_url="https://radar.example",
                openai_model=Provider.model,
            ),
            **settings_changes,
        )
        self.options = StageOptions(
            searches_file=str(tmp_path / "missing-searches.yaml"),
            companies_file=str(tmp_path / "missing-companies.yaml"),
        )
        self.configure(searches=SEARCHES, profile=PROFILE)

    def configure(self, **values):
        with JobRepository(self.settings.database) as repository:
            for kind, value in values.items():
                repository.set_config(kind, json.dumps(value))

    def deps(self, settings=None):
        return StageDeps(
            database=self.settings.database,
            settings=settings or self.settings,
            options=self.options,
            output=self.tmp_path / "out",
            telegram=self.telegram,
            chat_id=CHAT,
            fetch_emails=self.emails,
            collect=self.collector,
            provider_factory=lambda: self.provider,
            now=self.clock.now,
            clock=self.clock.monotonic,
        )

    def client(self):
        return TestClient(create_app(lambda: self.settings, lambda settings: self.deps(settings)))

    def stage(self, name):
        return run_stage(name, self.deps())

    def repository(self):
        return JobRepository(self.settings.database)


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


# ------------------------------------------------------------------ cron auth


def test_cron_requires_configured_secret_and_bearer(tmp_path):
    unset = Harness(tmp_path, cron_secret="")
    assert unset.client().post("/api/cron/collect", headers=AUTH).status_code == 503
    client = Harness(tmp_path).client()
    assert client.post("/api/cron/collect").status_code == 401
    assert client.get("/api/cron/collect", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/cron/collect", headers={"Authorization": SECRET}).status_code == 401
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/cron/unknown", headers=AUTH).status_code == 404
    response = client.get("/api/cron/collect", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["status"] == "success"


# ------------------------------------------------------------------ stages


def test_every_stage_runs_and_repeats_idempotently(harness):
    # The fake provider scores only; drafting is covered by the agent tests.
    harness.options = replace(harness.options, score_limit=3, writer_limit=0)
    client = harness.client()
    expected = {
        "maintenance": "success", "collect": "success", "screen": "success",
        "score": "success", "crew": "success", "digest": "success",
    }
    for stage, status in expected.items():
        response = client.post(f"/api/cron/{stage}", headers=AUTH)
        assert response.status_code == 200, (stage, response.json())
        assert response.json()["status"] == status, (stage, response.json())
    digests = [text for _, text, _ in harness.telegram.messages if text.startswith("Job Radar ·")]
    assert len(digests) == 1
    assert "Technical match: 82/100" in digests[0]
    assert "Excel (7 days): https://radar.example/api/export.xlsx?exp=" in digests[0]
    calls = harness.provider.calls
    # Second round the same morning: nothing new is collected, scored or sent.
    assert client.post("/api/cron/collect", headers=AUTH).json()["status"] == "noop"
    assert client.post("/api/cron/screen", headers=AUTH).json()["status"] == "success"
    assert client.post("/api/cron/score", headers=AUTH).json()["scored"] == 0
    repeat = client.post("/api/cron/digest", headers=AUTH).json()
    assert repeat["telegram"] == "sent" and not repeat["sent_this_run"]
    assert harness.provider.calls == calls
    assert len([m for m in harness.telegram.messages if m[1].startswith("Job Radar ·")]) == 1
    assert len(harness.collector.calls) == 1
    status = client.get("/api/status", headers=AUTH).json()
    assert status["window"] == "2026-12-18"
    assert {run["stage"] for run in status["runs"]} == set(expected)


def test_collect_resumes_across_invocations_within_time_budget(harness):
    boards = [{"name": f"Co {i}", "ats": "greenhouse", "slug": f"co{i}"} for i in range(30)]
    harness.configure(companies={"companies": boards})
    harness.collector.seconds = 20
    results = []
    for _ in range(4):
        harness.clock.ticks = 0
        results.append(harness.stage("collect"))
        # Every invocation stops starting work before the 240 s budget minus reserve.
        assert harness.clock.ticks <= 240
    assert [r["complete"] for r in results[:3]] == [False, False, True]
    assert results[3]["status"] == "noop"
    assert sum(r["attempted"] for r in results[:3]) == 31
    # Each source exactly once in the window, boards keep their company names.
    assert sorted(harness.collector.calls) == sorted(["python-vienna"] + [f"greenhouse:co{i}" for i in range(30)])
    with harness.repository() as repository:
        progress = repository.collect_progress("2026-12-18")
    assert len(progress) == 31 and {row["status"] for row in progress.values()} == {"success"}


def test_failed_source_is_retried_once_then_left_for_the_next_window(harness):
    harness.collector.fail = {"python-vienna"}
    first = harness.stage("collect")
    assert first["status"] == "failed"
    second = harness.stage("collect")
    assert second["status"] == "failed" and second["complete"]
    assert harness.stage("collect")["status"] == "noop"
    assert harness.collector.calls == ["python-vienna", "python-vienna"]
    harness.clock.moment = MORNING + timedelta(hours=12)  # evening window
    harness.collector.fail = set()
    assert run_window(harness.clock.moment) == "2026-12-18-pm"
    assert harness.stage("collect")["status"] == "success"


def test_lock_contention_returns_busy_without_work(harness):
    client = harness.client()
    with harness.repository() as repository, pipeline_lock(repository):
        response = client.post("/api/cron/collect", headers=AUTH)
        assert response.status_code == 409
        assert response.json()["status"] == "busy"
        # Maintenance uses its own lock and is not blocked by the pipeline.
        assert client.post("/api/cron/maintenance", headers=AUTH).status_code == 200
    assert harness.collector.calls == []
    with harness.repository() as repository:
        assert [run["stage"] for run in repository.stage_runs()] == ["maintenance"]
    assert client.post("/api/cron/collect", headers=AUTH).status_code == 200


def test_database_lease_is_exclusive_until_released_or_expired(backend_database):
    with JobRepository(backend_database) as first, JobRepository(backend_database) as second:
        assert first.acquire_lease("pipeline", "a", 300)
        assert not second.acquire_lease("pipeline", "b", 300)
        first.release_lease("pipeline", "b")  # Another owner's release is a no-op.
        assert not second.acquire_lease("pipeline", "b", 300)
        first.release_lease("pipeline", "a")
        assert second.acquire_lease("pipeline", "b", -1)  # Already expired lease…
        assert first.acquire_lease("pipeline", "a", 300)  # …is taken over.
        assert first.lease("pipeline")["owner"] == "a"
        if first.is_postgres:
            with pytest.raises(RunAlreadyActiveError):
                with pipeline_lock(second):
                    pass


def test_schema_version_shortcut_skips_setup_until_version_changes(backend_database):
    with JobRepository(backend_database) as repository:
        assert repository.schema_setup_ran
    with JobRepository(backend_database) as repository:
        assert not repository.schema_setup_ran
        repository.connection.execute(
            "UPDATE schema_meta SET meta_value = 'old' WHERE meta_key = 'schema_version'"
        )
        repository.connection.commit()
    with JobRepository(backend_database) as repository:
        assert repository.schema_setup_ran
        row = repository.connection.execute(
            "SELECT meta_value FROM schema_meta WHERE meta_key = 'schema_version'"
        ).fetchone()
        assert row[0] == SCHEMA_VERSION


def test_stages_need_no_local_files_and_write_only_to_output(harness, tmp_path, monkeypatch):
    workdir = tmp_path / "readonly-cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    harness.options = replace(harness.options, score_limit=2, writer_limit=0)
    for stage in ("collect", "screen", "score", "crew", "digest", "maintenance"):
        assert harness.stage(stage)["status"] in {"success", "partial", "skipped"}, stage
    assert list(workdir.iterdir()) == []


def test_stage_options_from_environment():
    options = StageOptions.from_env(
        {"JOB_RADAR_SCORE_LIMIT": "4", "JOB_RADAR_INBOX": "false", "JOB_RADAR_TRIAGE_MAX_COST": "0.1"}
    )
    assert (options.score_limit, options.inbox, options.triage_max_cost) == (4, False, 0.1)
    with pytest.raises(ValueError):
        StageOptions.from_env({"JOB_RADAR_BUDGET_SECONDS": "299"})


# ------------------------------------------------------------------ AI budget


def test_daily_budget_stops_scoring_and_alerts_once(tmp_path):
    harness = Harness(tmp_path, ai_daily_budget_usd=0.01)
    harness.options = replace(harness.options, score_limit=5)
    harness.stage("collect")
    harness.stage("screen")
    with harness.repository() as repository:
        repository.record_ai_spend(
            {"entry_id": "earlier", "day": "2026-12-18", "operation": "score", "model": "m",
             "input_tokens": 0, "output_tokens": 0, "estimated_cost_usd": 0.02,
             "created_at": MORNING.isoformat()}
        )
    result = harness.stage("score")
    assert harness.provider.calls == 0
    assert result["budget_exhausted"] and result["skipped"] == 1
    assert result["alerts"] == {"ai_budget_exhausted": "sent"}
    assert harness.stage("crew")["alerts"] == {"ai_budget_exhausted": "already_sent"}
    alerts = [text for _, text, _ in harness.telegram.messages if "AI budget" in text]
    assert len(alerts) == 1


# ------------------------------------------------------------------ health + alerts


def test_health_reports_collect_freshness_failures_and_unknown_deliveries(harness):
    client = harness.client()
    first = client.get("/api/health")
    assert first.status_code == 503 and first.json() == {"status": "degraded", "failing": ["collect"]}
    assert client.get("/api/health", headers=AUTH).json()["checks"]["collect"]["ok"] is False
    harness.stage("collect")
    healthy = client.get("/api/health")
    assert healthy.status_code == 200, healthy.json()
    text = healthy.text
    for private in (SECRET, HOOK, CHAT, "python-vienna", "bot-token"):
        assert private not in text
    # Stage timestamps are wall-clock; move the health clock relative to them.
    harness.clock.moment = datetime.now(timezone.utc) + timedelta(hours=37)
    stale = client.get("/api/health", headers=AUTH).json()
    assert stale["status"] == "degraded" and not stale["checks"]["collect"]["ok"]
    harness.clock.moment = MORNING
    with harness.repository() as repository:
        repository.reserve_notification("daily:x:y", "{}")
        repository.mark_notification_unknown("daily:x:y")
    unknown = client.get("/api/health", headers=AUTH)
    assert unknown.status_code == 503
    assert unknown.json()["checks"]["telegram_outbox"]["unknown_deliveries"] == 1


def test_stage_failing_twice_degrades_health_and_alerts_once_per_day(harness):
    harness.collector.fail = {"python-vienna"}
    client = harness.client()
    assert client.post("/api/cron/collect", headers=AUTH).status_code == 500
    assert client.get("/api/health", headers=AUTH).json()["checks"]["stages"]["ok"] is True
    second = client.post("/api/cron/collect", headers=AUTH).json()
    health = client.get("/api/health", headers=AUTH)
    assert health.status_code == 503
    assert health.json()["checks"]["stages"]["failed_twice"] == ["collect"]
    assert second["alerts"]["stage_failed:collect"] == "sent"
    client.post("/api/cron/maintenance", headers=AUTH)
    client.post("/api/cron/screen", headers=AUTH)
    alerts = [text for _, text, _ in harness.telegram.messages if "failed twice" in text]
    assert len(alerts) == 1
    harness.clock.moment = MORNING + timedelta(days=1)
    client.post("/api/cron/maintenance", headers=AUTH)
    alerts = [text for _, text, _ in harness.telegram.messages if "failed twice" in text]
    assert len(alerts) == 2


def test_gmail_invalid_grant_is_a_health_signal_and_alert(harness):
    def revoked(limit):
        raise RuntimeError("invalid_grant: Token has been expired or revoked.")

    harness.emails = revoked
    result = harness.stage("collect")
    assert result["status"] == "partial"  # The saved search still ran.
    assert result["alerts"]["gmail_invalid_grant"] == "sent"
    health = harness.client().get("/api/health")
    assert health.status_code == 503 and health.json()["failing"] == ["gmail"]
    harness.emails = lambda limit: iter(())
    harness.clock.moment = MORNING + timedelta(hours=12)
    harness.stage("collect")
    assert harness.client().get("/api/health").status_code == 200


def test_weekly_telegram_backup_is_opt_in(harness):
    assert StageOptions().telegram_backup is False
    assert StageOptions.from_env({"JOB_RADAR_TELEGRAM_BACKUP": "true"}).telegram_backup
    harness.stage("collect")
    assert harness.stage("maintenance")["backup"] == "disabled"
    assert harness.telegram.documents == []


def test_maintenance_sends_weekly_gzip_backup_once_per_week(harness):
    harness.options = replace(harness.options, telegram_backup=True)
    harness.stage("collect")
    first = harness.stage("maintenance")
    assert first["backup"] == "sent"
    assert harness.stage("maintenance")["backup"] == "already_sent"
    chat, name, content, caption = harness.telegram.documents[0]
    assert chat == CHAT and name.endswith(".json.gz") and "weekly backup" in caption
    document = json.loads(gzip.decompress(content))
    assert document["format"] == "job-radar-json-backup"
    assert len(document["tables"]["jobs"]) == 1
    harness.clock.moment = MORNING + timedelta(days=7)
    assert harness.stage("maintenance")["backup"] == "sent"
    assert len(harness.telegram.documents) == 2


# ------------------------------------------------------------------ digest


def test_evening_digest_is_sent_only_with_new_items(harness):
    harness.stage("collect")
    harness.stage("screen")
    assert harness.stage("digest")["sent_this_run"]
    harness.clock.moment = MORNING + timedelta(hours=12)
    harness.collector.calls.clear()
    harness.stage("collect")  # Same vacancy again: nothing new to alert.
    harness.collector.calls.clear()
    evening = harness.stage("digest")
    assert evening["telegram"] == "nothing_new"
    assert len([m for m in harness.telegram.messages if m[1].startswith("Job Radar ·")]) == 1


def test_digest_summarizes_many_sources(harness):
    boards = [{"name": f"Co {i}", "ats": "lever", "slug": f"co{i}"} for i in range(20)]
    harness.configure(companies={"companies": boards})
    harness.collector.fail = {"lever:co3"}
    for _ in range(3):
        harness.clock.ticks = 0
        harness.stage("collect")
    harness.stage("screen")
    harness.stage("digest")
    text = next(t for _, t, _ in harness.telegram.messages if t.startswith("Job Radar ·"))
    assert "Sources: 21" in text and "Needs attention: lever:co3" in text
    assert len(text) < 4096


# ------------------------------------------------------------------ webhook


def seed_vacancy(harness, key_index=7):
    harness.collector = Collector(harness.clock)
    harness.stage("collect")
    with harness.repository() as repository:
        return repository.dedupe_keys()[0]


def callback_update(update_id, data, chat=CHAT, callback_id="cb-1"):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": callback_id, "data": data,
            "message": {"message_id": 5, "chat": {"id": int(chat)}},
        },
    }


def test_webhook_checks_secret_and_chat_and_applies_exactly_once(harness):
    key = seed_vacancy(harness)
    client = harness.client()
    hook = {"X-Telegram-Bot-Api-Secret-Token": HOOK}
    update = callback_update(1, f"applyjob:{key}")
    assert client.post("/api/telegram", json=update).status_code == 401
    assert client.post(
        "/api/telegram", json=update, headers={"X-Telegram-Bot-Api-Secret-Token": "nope"}
    ).status_code == 401
    foreign = client.post("/api/telegram", json=callback_update(2, f"applyjob:{key}", "999"),
                          headers=hook)
    assert foreign.status_code == 200 and foreign.json()["ignored"] == "chat"
    assert client.post("/api/telegram", content=b"not json", headers=hook).status_code == 200
    first = client.post("/api/telegram", json=update, headers=hook)
    assert first.json()["result"] == "callback"
    repeat = client.post("/api/telegram", json=update, headers=hook)
    assert repeat.json()["result"] == "duplicate"
    # A redelivery under a new update id carries the same callback id: ledger replay.
    client.post("/api/telegram", json=callback_update(3, f"applyjob:{key}"), headers=hook)
    with harness.repository() as repository:
        assert repository.application_for(key)["state"] == "applied"
        assert repository.application_for(key)["revision"] == 1
        events = repository.application_event_states_since("2000-01-01")
    assert events == ["applied"]
    assert harness.telegram.answers == [("cb-1", "Applied"), ("cb-1", "Applied")]


def test_webhook_failure_is_retried_once_then_abandoned(harness, monkeypatch):
    from job_radar import telegram

    key = seed_vacancy(harness)
    client = harness.client()
    hook = {"X-Telegram-Bot-Api-Secret-Token": HOOK}
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("database hiccup")

    monkeypatch.setattr(telegram, "process_callback", broken)
    update = callback_update(21, f"applyjob:{key}")
    assert client.post("/api/telegram", json=update, headers=hook).status_code == 500
    second = client.post("/api/telegram", json=update, headers=hook)
    assert second.status_code == 200 and second.json()["result"] == "abandoned"
    third = client.post("/api/telegram", json=update, headers=hook)
    assert third.json()["result"] == "duplicate" and len(calls) == 2


def test_webhook_unconfigured_and_commands(tmp_path):
    assert Harness(tmp_path, telegram_webhook_secret="").client().post(
        "/api/telegram", json={"update_id": 1}
    ).status_code == 503
    harness = Harness(tmp_path)
    client = harness.client()
    hook = {"X-Telegram-Bot-Api-Secret-Token": HOOK}
    message = {"update_id": 9, "message": {"text": "/export", "chat": {"id": int(CHAT)}}}
    assert client.post("/api/telegram", json=message, headers=hook).json()["result"] == "export"
    assert "https://radar.example/api/export.xlsx?exp=" in harness.telegram.messages[-1][1]
    status = {"update_id": 10, "message": {"text": "/status", "chat": {"id": int(CHAT)}}}
    assert client.post("/api/telegram", json=status, headers=hook).json()["result"] == "status"
    other = {"update_id": 11, "message": {"text": "hello", "chat": {"id": int(CHAT)}}}
    assert client.post("/api/telegram", json=other, headers=hook).json()["result"] == "ignored"


def test_long_board_keys_use_hashed_callback_data(harness):
    from job_radar.telegram import application_callback, resolve_application_key

    key = "smartrecruiters:" + "a" * 40 + ":" + "7" * 20
    data = application_callback("applyjob", key)
    assert len(data.encode()) <= 64 and data.startswith("applyjob:#")
    assert application_callback("skipjob", "linkedin:1") == "skipjob:linkedin:1"
    seeded = seed_vacancy(harness)
    with harness.repository() as repository:
        assert resolve_application_key(repository, application_callback("x", seeded)[2:]) == seeded
        digest = application_callback("applyjob", seeded + "x" * 60).split(":", 1)[1]
        assert resolve_application_key(repository, digest) is None


# ------------------------------------------------------------------ export links


def test_signed_export_links_valid_expired_tampered(harness):
    seed_vacancy(harness)
    client = harness.client()
    key = signing_key("", SECRET)
    now = MORNING.timestamp()
    link = export_link("https://radar.example", key, now).replace("https://radar.example", "")
    response = client.get(link)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert response.content[:2] == b"PK"
    expired = int(now) - 1
    assert client.get(f"/api/export.xlsx?exp={expired}&sig={sign(key, expired)}").status_code == 403
    future = int(now) + 3600
    assert client.get(f"/api/export.xlsx?exp={future}&sig={'0' * 64}").status_code == 403
    assert client.get(f"/api/export.xlsx?exp={future + 1}&sig={sign(key, future)}").status_code == 403
    too_far = int(now) + 30 * 24 * 3600
    assert client.get(f"/api/export.xlsx?exp={too_far}&sig={sign(key, too_far)}").status_code == 403
    assert client.get("/api/export.xlsx").status_code == 403
    assert signing_key("explicit", SECRET) == b"explicit"
    assert Harness(harness.tmp_path, cron_secret="").client().get(link).status_code == 503


# ------------------------------------------------------------------ Gmail on serverless


def test_gmail_token_json_is_validated_and_invalid_grant_is_clear(monkeypatch):
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials

    from job_radar.gmail import GmailAuthError, credentials_from_token_json

    with pytest.raises(GmailAuthError, match="not valid JSON"):
        credentials_from_token_json("{")
    with pytest.raises(GmailAuthError, match="refresh_token"):
        credentials_from_token_json(json.dumps({"client_id": "x"}))
    token = json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": "s"})

    def revoked(self, request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(Credentials, "refresh", revoked)
    with pytest.raises(GmailAuthError, match="invalid_grant") as failure:
        credentials_from_token_json(token)
    assert "Token has been" not in str(failure.value)
    monkeypatch.setattr(Credentials, "refresh", lambda self, request: None)
    assert credentials_from_token_json(token).refresh_token == "r"


def test_gmail_token_export_prints_minimal_json_to_stdout(tmp_path, monkeypatch, capsys):
    from job_radar import cli

    token = tmp_path / "token.json"
    token.write_text(json.dumps({
        "token": "access-token", "refresh_token": "refresh", "client_id": "client",
        "client_secret": "secret", "expiry": "2026-01-01T00:00:00Z",
    }))
    monkeypatch.setattr("sys.argv", ["job-radar", "gmail-token-export", "--token", str(token)])
    cli.main()
    captured = capsys.readouterr()
    value = json.loads(captured.out)
    assert value["refresh_token"] == "refresh" and "token" not in value
    assert "access-token" not in captured.out + captured.err
    assert "WARNING" in captured.err


# ------------------------------------------------------------------ Telegram client


def test_webhook_cli_sets_secret_and_allowed_updates(tmp_path, monkeypatch, capsys):
    from job_radar import cli, telegram

    calls = []

    class FakeClient:
        def __init__(self, token):
            calls.append(("init", token))

        def set_webhook(self, url, secret, allowed, drop_pending_updates=False):
            calls.append(("set", url, secret, allowed, drop_pending_updates))
            return True

        def webhook_info(self):
            return {"url": "https://radar.example/api/telegram", "pending_update_count": 2}

    monkeypatch.setattr(telegram, "TelegramApiClient", FakeClient)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", HOOK)
    monkeypatch.chdir(tmp_path)
    url = "https://radar.example/api/telegram"
    monkeypatch.setattr("sys.argv", ["job-radar", "telegram-webhook-set", "--url", url])
    cli.main()
    assert calls[-1] == ("set", url, HOOK, ["callback_query", "message"], False)
    monkeypatch.setattr("sys.argv", ["job-radar", "telegram-webhook-info"])
    cli.main()
    assert "Pending updates: 2" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["job-radar", "telegram-webhook-set", "--url",
                                     "http://radar.example/api/telegram"])
    with pytest.raises(ValueError):
        cli.main()


def test_send_document_builds_multipart_without_network(monkeypatch):
    from job_radar import telegram

    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"ok": True, "result": {"message_id": 77}}).encode()

    def urlopen(request, timeout):
        captured.update(url=request.full_url, data=request.data,
                        type=request.get_header("Content-type"))
        return Response()

    monkeypatch.setattr(telegram.urllib.request, "urlopen", urlopen)
    client = telegram.TelegramApiClient("TOKEN")
    assert client.send_document("1", "backup.json.gz", b"\x1f\x8bdata", "caption") == 77
    assert captured["url"].endswith("/sendDocument")
    assert captured["type"].startswith("multipart/form-data; boundary=")
    assert b'filename="backup.json.gz"' in captured["data"] and b"\x1f\x8bdata" in captured["data"]


# ------------------------------------------------------------------ deployment files


def test_requirements_match_pyproject_dependencies():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    lines = [
        line.strip() for line in (ROOT / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert sorted(lines) == sorted(project["dependencies"])
    assert (ROOT / ".python-version").read_text().strip() == "3.12"


def test_vercel_config_targets_known_stages_in_vienna_time():
    from job_radar.stages import STAGES

    config = json.loads((ROOT / "vercel.json").read_text())
    assert "crons" not in config
    function = config["functions"]["api/index.py"]
    assert function["maxDuration"] == 300
    assert StageOptions().budget_seconds < function["maxDuration"]
    stages = set()
    for name, schedule in config["schedules"].items():
        assert schedule["timezone"] == "Europe/Vienna"
        assert schedule["path"].startswith("/api/cron/")
        stage = schedule["path"].rsplit("/", 1)[1]
        assert stage in STAGES, name
        stages.add(stage)
        minute, hour, *rest = schedule["schedule"].split()
        assert rest == ["*", "*", "*"] and minute.isdigit() and hour.isdigit()
    assert stages == set(STAGES)
    ignored = (ROOT / ".vercelignore").read_text().split()
    assert {".env", "data/", "secrets/"} <= set(ignored)
