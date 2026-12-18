"""HTTP surface for Vercel (M5): cron stages, Telegram webhook, health, status, export.

Thin by design: authentication and HTTP mapping live here, all behaviour lives in
``job_radar.stages``, ``job_radar.health`` and the existing pipeline modules.
"""

import hmac
import json
import tempfile
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from job_radar.config import Settings
from job_radar.errors import error_label
from job_radar.logs import log_event

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
NO_STORE = {"Cache-Control": "no-store"}
# Telegram updates for callbacks and commands are a few KB; refuse anything larger
# before parsing (Vercel itself caps request bodies at 4.5 MB).
MAX_WEBHOOK_BYTES = 64 * 1024


def _same(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


def _bearer_ok(request: Request, secret: str) -> bool:
    return _same(request.headers.get("authorization", ""), f"Bearer {secret}")


def _json(status: int, body: dict) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=NO_STORE)


class LenientTelegram:
    """Webhook replies: a rejected answer/edit (stale query, unchanged text) is not fatal."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        from job_radar.telegram import TelegramRejectedRequest

        try:
            self._inner.answer_callback(callback_query_id, text)
        except TelegramRejectedRequest:
            pass

    def edit_message(self, *args: Any, **kwargs: Any) -> None:
        from job_radar.telegram import TelegramRejectedRequest

        try:
            self._inner.edit_message(*args, **kwargs)
        except TelegramRejectedRequest:
            pass


def _update_chat(update: dict) -> tuple[str, str]:
    """(kind, chat id) of a callback or message update; ('other', '') otherwise."""
    if isinstance(update.get("callback_query"), dict):
        message = update["callback_query"].get("message") or {}
        return "callback_query", str((message.get("chat") or {}).get("id", ""))
    if isinstance(update.get("message"), dict):
        return "message", str((update["message"].get("chat") or {}).get("id", ""))
    return "other", ""


def create_app(
    settings_factory: Callable[[], Settings] = Settings.from_env,
    deps_factory: Callable[[Settings], Any] | None = None,
) -> FastAPI:
    """``deps_factory(settings)`` returns ``StageDeps``; tests inject fakes."""
    if deps_factory is None:
        from job_radar.stages import production_deps

        def deps_factory(settings: Settings):
            return production_deps(settings)

    app = FastAPI(title="Job Radar", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(Exception)
    async def unexpected(_request: Request, error: Exception) -> JSONResponse:
        # Never return exception text or tracebacks; the type is enough for the logs.
        log_event("http_error", error=error_label(error))
        return _json(500, {"error": "internal error"})

    def settings() -> Settings:
        return settings_factory()

    def repository(deps):
        from job_radar.storage import JobRepository

        return JobRepository(deps.database)

    @app.get("/api/health")
    def health(request: Request) -> JSONResponse:
        """Public: status and failing check names only. Bearer CRON_SECRET: full checks."""
        from job_radar.health import evaluate_health

        try:
            config = settings()
            deps = deps_factory(config)
            with repository(deps) as repo:
                result = evaluate_health(repo, deps.now(), config.ai_daily_budget_usd)
        except Exception as error:
            log_event("health", status="unavailable", error=error_label(error))
            return _json(503, {"status": "unavailable", "failing": ["database"]})
        code = 200 if result["status"] == "ok" else 503
        if config.cron_secret and _bearer_ok(request, config.cron_secret):
            return _json(code, result)
        failing = sorted(name for name, check in result["checks"].items() if not check["ok"])
        return _json(code, {"status": result["status"], "failing": failing})

    @app.api_route("/api/cron/{stage}", methods=["GET", "POST"])
    def cron(stage: str, request: Request) -> JSONResponse:
        from job_radar.stages import STAGES, run_stage

        config = settings()
        if not config.cron_secret:
            return _json(503, {"error": "CRON_SECRET is not configured"})
        if not _bearer_ok(request, config.cron_secret):
            return _json(401, {"error": "unauthorized"})
        if stage not in STAGES:
            return _json(404, {"error": "unknown stage", "stages": list(STAGES)})
        try:
            result = run_stage(stage, deps_factory(config))
        except Exception as error:
            log_event("stage", stage=stage, status="error", error=error_label(error))
            return _json(500, {"stage": stage, "status": "error", "error": error_label(error)})
        status = {"busy": 409, "failed": 500}.get(result["status"], 200)
        return _json(status, result)

    @app.get("/api/status")
    def status(request: Request) -> JSONResponse:
        from job_radar.stages import stage_status

        config = settings()
        if not config.cron_secret:
            return _json(503, {"error": "CRON_SECRET is not configured"})
        if not _bearer_ok(request, config.cron_secret):
            return _json(401, {"error": "unauthorized"})
        deps = deps_factory(config)
        with repository(deps) as repo:
            return _json(200, stage_status(repo, deps.now()))

    @app.post("/api/telegram")
    async def telegram_webhook(request: Request) -> JSONResponse:
        config = settings()
        if not (
            config.telegram_webhook_secret and config.telegram_chat_id
            and config.telegram_bot_token
        ):
            # 503 before claiming the update: Telegram keeps retrying until it is fixed.
            return _json(503, {"error": "Telegram webhook is not configured"})
        header = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not _same(header, config.telegram_webhook_secret):
            return _json(401, {"error": "unauthorized"})
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_WEBHOOK_BYTES:
            return _json(413, {"error": "payload too large"})
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_WEBHOOK_BYTES:
                return _json(413, {"error": "payload too large"})
        try:
            update = json.loads(body)
        except Exception:
            return _json(200, {"ok": True, "ignored": "malformed"})
        if not isinstance(update, dict) or type(update.get("update_id")) is not int:
            return _json(200, {"ok": True, "ignored": "malformed"})
        kind, chat = _update_chat(update)
        if kind == "other":
            return _json(200, {"ok": True, "ignored": "unsupported"})
        if not _same(chat, str(config.telegram_chat_id)):
            log_event("telegram_update", kind=kind, result="foreign_chat")
            return _json(200, {"ok": True, "ignored": "chat"})
        try:
            result = await run_in_threadpool(_process_update, config, update, kind)
        except Exception as error:
            # Telegram retries non-2xx deliveries; processing is idempotent.
            log_event("telegram_update", kind=kind, result="error", error=error_label(error))
            return _json(500, {"ok": False})
        log_event("telegram_update", kind=kind, result=result)
        return _json(200, {"ok": True, "result": result})

    def _process_update(config: Settings, update: dict, kind: str) -> str:
        from job_radar.telegram import process_callback

        deps = deps_factory(config)
        if deps.telegram is None:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")
        telegram = LenientTelegram(deps.telegram)
        update_id = int(update["update_id"])
        with repository(deps) as repo:
            claimed = repo.claim_telegram_update(update_id, kind)
            if claimed in {"done", "abandoned"}:
                return "duplicate"
            try:
                if kind == "callback_query":
                    profile_hash = _profile_hash(repo, config)
                    process_callback(
                        repo, telegram, config.telegram_chat_id, update["callback_query"],
                        profile_hash, config.openai_model,
                    )
                    outcome = "callback"
                else:
                    outcome = _command(repo, telegram, config, deps, update["message"])
            except Exception as error:
                if claimed == "failed":
                    # Second failure: stop Telegram's retries so later updates still flow.
                    repo.finish_telegram_update(update_id, "abandoned")
                    log_event("telegram_update", kind=kind, result="abandoned",
                              error=error_label(error))
                    return "abandoned"
                repo.finish_telegram_update(update_id, "failed")
                raise
            repo.finish_telegram_update(update_id, "done")
            return outcome

    @app.get("/api/export.xlsx")
    def export(request: Request) -> Response:
        from job_radar.signing import signing_key, verify

        config = settings()
        key = signing_key(config.export_signing_key, config.cron_secret)
        if key is None:
            return _json(503, {"error": "export signing is not configured"})
        deps = deps_factory(config)
        params = request.query_params
        now = deps.now().timestamp()
        if not verify(key, params.get("exp", ""), params.get("sig", ""), now):
            return _json(403, {"error": "invalid or expired link"})
        with repository(deps) as repo:
            content = _workbook(repo, config)
        return Response(
            content,
            media_type=XLSX,
            headers={
                **NO_STORE,
                "Content-Disposition": 'attachment; filename="job-radar.xlsx"',
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    return app


def _profile_hash(repository, settings: Settings) -> str | None:
    from job_radar.candidate import candidate_profile_hash, load_candidate_profile

    try:
        profile = load_candidate_profile(settings.candidate_profile_path, repository)
    except (FileNotFoundError, ValueError):
        return None
    return candidate_profile_hash(profile)


def _workbook(repository, settings: Settings) -> bytes:
    from job_radar.daily import review_rows
    from job_radar.workbook import export_workbook

    rows = review_rows(repository, _profile_hash(repository, settings), settings.openai_model)
    # /tmp is the only writable place on Vercel; the file never outlives the request.
    with tempfile.TemporaryDirectory(prefix="job-radar-export-") as directory:
        path = Path(directory) / "vacancies.xlsx"
        export_workbook(rows, path)
        return path.read_bytes()


def _command(repository, telegram, settings: Settings, deps, message: dict) -> str:
    """Owner-chat commands: /status and /export. Everything else is ignored."""
    text = str(message.get("text") or "").strip().split("@")[0].lower()
    if text == "/status":
        from job_radar.health import evaluate_health

        health = evaluate_health(repository, deps.now(), settings.ai_daily_budget_usd)
        failing = [name for name, check in health["checks"].items() if not check["ok"]]
        reply = f"Job Radar: {health['status']}" + (
            f" ({', '.join(failing)})" if failing else ""
        )
        last = health["checks"]["collect"].get("last_success_at")
        if last:
            reply += f"\nLast collection: {last}"
        telegram.send_message(settings.telegram_chat_id, reply)
        return "status"
    if text == "/export":
        from job_radar.signing import export_link, signing_key

        key = signing_key(settings.export_signing_key, settings.cron_secret)
        if not settings.public_base_url or key is None:
            reply = "Export link unavailable: set PUBLIC_BASE_URL and CRON_SECRET."
        else:
            reply = "Excel (7 days): " + export_link(
                settings.public_base_url, key, deps.now().timestamp()
            )
        telegram.send_message(settings.telegram_chat_id, reply)
        return "export"
    return "ignored"
