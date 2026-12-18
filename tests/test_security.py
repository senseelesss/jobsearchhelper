"""Wave-3 security review regressions: endpoint hardening, signing, SSRF, privacy.

Fakes only: no network calls to job sites, Telegram, Gmail, Vercel or AI.
"""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from job_radar.signing import sign, signing_key, verify
from job_radar.web import MAX_WEBHOOK_BYTES, create_app
from test_serverless import AUTH, CHAT, HOOK, MORNING, SECRET, Harness, callback_update, seed_vacancy

ROOT = Path(__file__).resolve().parent.parent
HOOK_HEADER = {"X-Telegram-Bot-Api-Secret-Token": HOOK}


def test_public_health_is_minimal_and_full_detail_needs_the_cron_secret(tmp_path):
    harness = Harness(tmp_path)
    harness.stage("collect")
    client = harness.client()
    public = client.get("/api/health")
    assert public.status_code == 200
    assert public.json() == {"status": "ok", "failing": []}
    assert public.headers["cache-control"] == "no-store"
    wrong = client.get("/api/health", headers={"Authorization": "Bearer nope"}).json()
    assert set(wrong) == {"status", "failing"}
    detailed = client.get("/api/health", headers=AUTH).json()
    assert {"collect", "stages", "telegram_outbox", "gmail", "ai_budget"} <= set(detailed["checks"])


def test_health_without_database_reports_only_a_label(tmp_path):
    def broken(_settings):
        raise RuntimeError("postgres://user:password@db.example/neondb unreachable")

    harness = Harness(tmp_path)
    client = TestClient(create_app(lambda: harness.settings, broken))
    response = client.get("/api/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "failing": ["database"]}
    assert "password" not in response.text


def test_unexpected_errors_never_return_exception_text(tmp_path):
    def broken(_settings):
        raise RuntimeError("secret detail postgres://user:password@host/db")

    harness = Harness(tmp_path)
    client = TestClient(
        create_app(lambda: harness.settings, broken), raise_server_exceptions=False
    )
    for response in (
        client.get("/api/status", headers=AUTH),
        client.post("/api/cron/collect", headers=AUTH),
    ):
        assert response.status_code == 500
        assert "password" not in response.text and "Traceback" not in response.text
    # Settings errors (e.g. a malformed DATABASE_URL) are hidden too.
    def bad_settings():
        raise ValueError("DATABASE_URL must start with postgres:// (got mysql://u:pw@h)")

    client = TestClient(create_app(bad_settings, broken), raise_server_exceptions=False)
    response = client.post("/api/cron/collect", headers=AUTH)
    assert response.status_code == 500 and response.json() == {"error": "internal error"}


def test_docs_and_openapi_are_disabled(tmp_path):
    client = Harness(tmp_path).client()
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_signature_check_rejects_malformed_input_without_errors():
    key = signing_key("", SECRET)
    now = MORNING.timestamp()
    good_exp = int(now) + 60
    good = sign(key, good_exp)
    assert verify(key, str(good_exp), good, now)
    assert not verify(key, str(good_exp), good.upper(), now)
    assert not verify(key, str(good_exp), "é" * 64, now)  # compare_digest TypeError before
    assert not verify(key, str(good_exp), good + "0", now)
    assert not verify(key, f" {good_exp}", good, now)
    assert not verify(key, "1e10", good, now)
    assert not verify(key, "9" * 40, good, now)
    assert not verify(key, None, None, now)
    other = signing_key("", "another-secret-value")
    assert not verify(other, str(good_exp), good, now)  # rotation revokes old links


def test_export_with_non_ascii_signature_is_403_not_500(tmp_path):
    client = Harness(tmp_path).client()
    expires = int(MORNING.timestamp()) + 60
    response = client.get(f"/api/export.xlsx?exp={expires}&sig=%C3%A9")
    assert response.status_code == 403


def test_webhook_refuses_oversized_payloads_before_parsing(tmp_path):
    harness = Harness(tmp_path)
    client = harness.client()
    big = {"update_id": 1, "message": {"text": "x" * (MAX_WEBHOOK_BYTES + 10),
                                       "chat": {"id": int(CHAT)}}}
    response = client.post("/api/telegram", json=big, headers=HOOK_HEADER)
    assert response.status_code == 413
    # Without the secret the size is irrelevant: 401 first.
    assert client.post("/api/telegram", json=big).status_code == 401
    assert harness.telegram.messages == []


def test_webhook_ignores_forged_shapes_and_injected_callback_data(tmp_path):
    harness = Harness(tmp_path)
    key = seed_vacancy(harness)
    client = harness.client()
    for update in (
        {"update_id": True, "message": {"text": "/export", "chat": {"id": int(CHAT)}}},
        {"update_id": "1", "message": {"text": "/export", "chat": {"id": int(CHAT)}}},
        [1, 2, 3],
        {"update_id": 5, "edited_message": {"text": "/export", "chat": {"id": int(CHAT)}}},
        {"update_id": 6, "callback_query": {"id": "x", "data": f"applyjob:{key}"}},
    ):
        response = client.post("/api/telegram", json=update, headers=HOOK_HEADER)
        assert response.status_code == 200 and response.json().get("ignored"), update
    for index, data in enumerate((
        f"applyjob:{key}' OR 1=1 --",
        "applyjob:../../etc/passwd",
        "cover:semantic-zz",
        "applied:semantic-abc;DROP TABLE jobs",
        "x" * 300,
    ), start=50):
        response = client.post(
            "/api/telegram", json=callback_update(index, data, callback_id=f"cb{index}"),
            headers=HOOK_HEADER,
        )
        assert response.status_code == 200
    assert {text for _, text in harness.telegram.answers} <= {
        "Unknown action", "Vacancy unavailable"
    }
    with harness.repository() as repository:
        assert repository.application_for(key) == {'revision': 0, 'state': 'not_applied'}
        assert len(repository.dedupe_keys()) == 1
    assert harness.telegram.messages == []


def test_foreign_chat_commands_never_reveal_export_links(tmp_path):
    harness = Harness(tmp_path)
    client = harness.client()
    message = {"update_id": 9, "message": {"text": "/export", "chat": {"id": 999}}}
    assert client.post("/api/telegram", json=message, headers=HOOK_HEADER).json()["ignored"] == "chat"
    assert harness.telegram.messages == []


def test_ats_subdomain_slugs_cannot_inject_hosts():
    import pytest

    from job_radar.companies import Company
    from job_radar.sources.ats import api_url

    for slug in ("evil.com#", "x.attacker.net", "a/b", "a@b", "-a", "a" * 70, "a_b"):
        for ats in ("recruitee", "personio"):
            with pytest.raises(ValueError):
                Company("X", ats, slug)
    assert api_url(Company("X", "recruitee", "Acme-1")) == "https://acme-1.recruitee.com/api/offers/"
    # Path-based ATS slugs are percent-encoded into a fixed host.
    url = api_url(Company("X", "greenhouse", "a.b-c_d"))
    assert url.startswith("https://boards-api.greenhouse.io/v1/boards/a.b-c_d/")


def test_personio_xml_with_entities_is_refused():
    from job_radar.companies import Company
    from job_radar.sources.ats import parse_board

    bomb = (
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;&lol;">]><workzag-jobs>&lol2;</workzag-jobs>'
    )
    external = (
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
        "<workzag-jobs>&e;</workzag-jobs>"
    )
    for document in (bomb, external):
        batch = parse_board(document, Company("X", "personio", "acme"), status_code=200)
        assert batch.status == "failed" and not batch.jobs


def test_coach_keywords_cannot_add_path_segments():
    from job_radar.agents.coach import search_urls
    from job_radar.searches import validate_search_url

    urls = dict(search_urls("../../admin ?x=1#frag"))
    assert "/../" not in urls["karriere"] and "#" not in urls["karriere"]
    assert urls["karriere"].startswith("https://www.karriere.at/jobs/")
    assert validate_search_url(urls["karriere"]).url.startswith("https://www.karriere.at/jobs/")
    assert "#" not in urls["linkedin"]


def test_card_keyboard_drops_non_http_urls():
    from job_radar.telegram import card_keyboard

    row = {"semantic_key": "semantic-abc", "url": "javascript:alert(1)"}
    buttons = [button for line in card_keyboard(row)["inline_keyboard"] for button in line]
    assert all("url" not in button for button in buttons)
    row["url"] = "https://www.linkedin.com/jobs/view/1/"
    assert card_keyboard(row)["inline_keyboard"][0][0]["url"] == row["url"]


def test_ignore_files_keep_private_state_out_of_git_and_vercel():
    vercel = set((ROOT / ".vercelignore").read_text().split())
    assert {".env", ".env.*", "data/", "secrets/", "outputs/", "*.db"} <= vercel
    for path in (".env", ".env.local", ".env.production", "data/jobs.db", "secrets/token.json",
                 "data/candidate_profile.yaml", "outputs/daily/report.json"):
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", path], cwd=ROOT, check=False
        ).returncode == 0
        assert ignored, path
    assert subprocess.run(
        ["git", "check-ignore", "-q", ".env.example"], cwd=ROOT, check=False
    ).returncode == 1


def test_env_example_lists_every_production_variable_without_values():
    text = (ROOT / ".env.example").read_text()
    names = {line.split("=", 1)[0].lstrip("# ") for line in text.splitlines() if "=" in line}
    required = {
        "DATABASE_URL", "CRON_SECRET", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        "TELEGRAM_WEBHOOK_SECRET", "PUBLIC_BASE_URL", "GMAIL_TOKEN_JSON", "OPENAI_API_KEY",
        "AI_DAILY_BUDGET_USD", "EXPORT_SIGNING_KEY", "JOB_RADAR_TELEGRAM_BACKUP",
    }
    assert required <= names
    for line in text.splitlines():
        if line.startswith(("CRON_SECRET=", "TELEGRAM_BOT_TOKEN=", "OPENAI_API_KEY=",
                            "TELEGRAM_WEBHOOK_SECRET=", "GMAIL_TOKEN_JSON=")):
            assert line.endswith("="), line


def test_stage_results_and_logs_carry_no_secrets(tmp_path, capsys):
    harness = Harness(tmp_path)
    harness.settings = replace(harness.settings, openai_api_key="sk-test-secret-key")
    client = harness.client()
    texts = [client.post(f"/api/cron/{stage}", headers=AUTH).text
             for stage in ("collect", "screen", "digest", "maintenance")]
    texts.append(client.get("/api/status", headers=AUTH).text)
    texts.append(capsys.readouterr().out)
    for text in texts:
        for private in (SECRET, HOOK, "bot-token", "sk-test-secret-key"):
            assert private not in text
    logs = [json.loads(line) for line in texts[-1].splitlines() if line.startswith("{")]
    assert logs and all(CHAT not in json.dumps(record) for record in logs)


def test_webhook_without_bot_token_is_503_and_does_not_burn_the_update(tmp_path):
    harness = Harness(tmp_path, telegram_bot_token="")
    client = harness.client()
    message = {"update_id": 4, "message": {"text": "/status", "chat": {"id": int(CHAT)}}}
    for _ in range(3):
        assert client.post("/api/telegram", json=message, headers=HOOK_HEADER).status_code == 503
    harness.settings = replace(harness.settings, telegram_bot_token="bot-token")
    response = client.post("/api/telegram", json=message, headers=HOOK_HEADER)
    assert response.json()["result"] == "status"
