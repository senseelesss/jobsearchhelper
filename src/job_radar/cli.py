import argparse
import csv
import json
from pathlib import Path

from job_radar.config import Settings
from job_radar.exporting import collapse_semantic
from job_radar.storage import JobRepository

DEFAULT_RUN_DATABASE = "data/mvp-v1-test.db"
CONFIG_KINDS = ("profile", "searches", "companies")


def _database(args, settings: Settings) -> Path | str:
    """--database wins; otherwise DATABASE_URL; otherwise the local SQLite file."""
    from job_radar.db import database_target

    return database_target(args.database or settings.database_url or DEFAULT_RUN_DATABASE)


def _profile(settings: Settings, database: Path | str | None = None) -> dict:
    """Private profile from its file, or from the database config when the file is absent."""
    from job_radar.candidate import load_candidate_profile

    path = settings.candidate_profile_path
    if path.exists():
        return load_candidate_profile(path)
    with JobRepository(database or settings.database) as repository:
        return load_candidate_profile(path, repository)


def _searches(path: Path, database: Path | str):
    from job_radar.searches import load_searches

    if path.exists():
        return load_searches(path)
    with JobRepository(database) as repository:
        return load_searches(path, repository)


def _config_document(kind: str, path: Path):
    import yaml

    from job_radar.searches import parse_searches

    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if kind == "profile":
        if not isinstance(value, dict) or not value:
            raise ValueError("Candidate profile must be a non-empty YAML object")
    elif kind == "searches":
        parse_searches(value)
    else:
        from job_radar.companies import parse_companies

        if not isinstance(value, dict):
            raise ValueError("Expected a YAML mapping with a companies list")
        parse_companies(value, include_disabled=True)
    return value


def _config_summary(value) -> list[str]:
    """Structure only: never print private values."""
    if isinstance(value, list):
        return [f"items: {len(value)}"]
    lines = []
    for key, item in value.items():
        if isinstance(item, (list, dict)):
            lines.append(f"{key}: {len(item)} {'items' if isinstance(item, list) else 'keys'}")
        else:
            lines.append(f"{key}: {'set' if item not in (None, '') else 'empty'}")
    return lines


def _config_push(args, settings: Settings) -> None:
    value = _config_document(args.kind, Path(args.file))
    database = _database(args, settings)
    with JobRepository(database) as repository:
        repository.set_config(args.kind, json.dumps(value, ensure_ascii=False, sort_keys=True))
    backend = "postgres" if isinstance(database, str) else str(database)
    print(f"Stored {args.kind} configuration in {backend}")
    for line in _config_summary(value):
        print(f"  {line}")


def _config_show(args, settings: Settings) -> None:
    with JobRepository(_database(args, settings)) as repository:
        value = repository.config_value(args.kind)
        updated_at = repository.config_updated_at(args.kind)
    if value is None:
        print(f"No {args.kind} configuration stored; run config-push")
        raise SystemExit(1)
    print(f"{args.kind}: updated_at={updated_at}")
    for line in _config_summary(value):
        print(f"  {line}")


def _scrape(args: argparse.Namespace) -> None:
    from job_radar.http import HttpClient
    from job_radar.sources.browser import PlaywrightClient
    from job_radar.sources import karriere, linkedin
    from job_radar.collection import collect_search
    from job_radar.searches import validate_search_url

    client = (
        PlaywrightClient(timeout_seconds=20, headed=args.headed)
        if args.transport == "playwright"
        else HttpClient(timeout_seconds=20, rate_limit_seconds=2, retries=0)
    )
    source = args.source or (validate_search_url(args.url).source if args.url else "karriere")
    default_locations = {"karriere": "wien", "linkedin": "Vienna, Austria"}
    builders = {"karriere": karriere.search_url, "linkedin": linkedin.search_url}
    url = args.url or builders[source](args.query, args.location or default_locations[source])
    if validate_search_url(url).source != source:
        raise ValueError("--source does not match --url")
    result = collect_search(client, url, limit=args.limit, max_pages=args.pages, details=args.details)
    output = Path(args.output or f"outputs/{source}-probe/jobs.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {**result.to_dict(), "transport": args.transport},
            ensure_ascii=False, indent=2,
        ), encoding="utf-8"
    )
    print(
        f"Scrape {source}: status={result.status}; jobs={len(result.jobs)}; "
        f"cards={result.cards_seen}; invalid={result.invalid_cards}; "
        f"pages={result.pages_fetched}; stop={result.stop_reason}; "
        f"coverage_complete={str(result.coverage_complete).lower()}; output={output}"
    )
    if result.error:
        print(result.error)
        if args.transport == "playwright" and result.http_status is None:
            print(
                'Check installation: pip install -e ".[scraping]"; '
                "python -m playwright install chromium; or try --transport http."
            )
    if result.status not in {"success", "empty"}:
        raise SystemExit(1)


def _search_add(args):
    import yaml
    from job_radar.searches import validate_search_url, load_searches
    path = Path(args.file)
    search = validate_search_url(args.url, args.name)
    data = yaml.safe_load(path.read_text()) if path.exists() else {"searches": []}
    if not isinstance(data, dict) or not isinstance(data.get("searches"), list):
        raise ValueError("Invalid existing search configuration")
    if any(item.get("name") == search.name for item in data["searches"]):
        raise ValueError("Search name already exists; edit the YAML to change it")
    candidate = {"searches": data["searches"] + [{"name":search.name, "url":search.url, "enabled":True}]}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".pending.yaml")
    try:
        temporary.write_text(yaml.safe_dump(candidate, allow_unicode=True, sort_keys=False))
        load_searches(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Saved search {search.name} ({search.source}) in {path}")


def _telegram_connect(args, settings):
    print("Checking Telegram connection...", flush=True)
    import getpass
    import os
    from dotenv import set_key
    from job_radar.telegram import TelegramApiClient
    token = settings.telegram_bot_token
    chat = settings.telegram_chat_id
    if args.command == "telegram-connect":
        token = token or getpass.getpass("BotFather bot token (hidden): ").strip()
        chat = chat or getpass.getpass("Your Telegram chat ID (hidden): ").strip()
    if not token or not chat:
        raise ValueError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, or run telegram-connect")
    client = TelegramApiClient(token)
    bot = client._call("getMe", {}, timeout=15)
    client._call("getChat", {"chat_id":chat}, timeout=15)
    if not bot.get("is_bot"):
        raise ValueError("Configured token is not a bot")
    if args.command == "telegram-connect":
        path = Path(".env")
        path.touch(mode=0o600, exist_ok=True)
        os.chmod(path, 0o600)
        set_key(str(path), "TELEGRAM_BOT_TOKEN", token)
        set_key(str(path), "TELEGRAM_CHAT_ID", chat)
        print("Telegram connected; settings saved privately in .env. Shell variables take precedence.")
    else:
        print("Telegram bot and chat access verified.")
    if args.test_message:
        client.send_message(chat, "Job Radar: Telegram connection test succeeded.")
        print("Test message sent.")


def _daily(args, settings):
    print("Preparing daily collection...", flush=True)
    from job_radar.collection import collect_search
    from job_radar.daily import daily_cycle
    from job_radar.http import HttpClient
    from job_radar.sources.browser import PlaywrightClient
    from job_radar.telegram import TelegramApiClient
    from job_radar.errors import error_label
    initial_errors = []
    try:
        searches = _searches(Path(args.searches), _database(args, settings))
    except Exception as error:
        searches = []
        initial_errors.append(f"Search configuration: {error_label(error)}")
    client = PlaywrightClient() if args.transport == "playwright" else HttpClient(15, 2, 1)
    boards = _load_boards(Path(args.companies), initial_errors, _database(args, settings))
    board_client = HttpClient(15, 1, 1)  # Official JSON/XML APIs never need a browser.
    boards_by_url = {board.url: board.company for board in boards}
    def collector(url):
        if url in boards_by_url:
            from job_radar.sources.ats import collect_board
            return collect_board(board_client, boards_by_url[url])
        return collect_search(client, url, limit=args.limit, max_pages=args.pages, details=args.details)
    def email_fetcher():
        from job_radar.gmail import fetch_messages
        service = _unattended_gmail(settings, "Authorize Gmail interactively with backfill before daily runs")
        return fetch_messages(service, "newer_than:10d (from:jobalerts-noreply@linkedin.com OR from:donotreply@jobalert.indeed.com)", limit=args.email_limit)
    provider = None
    profile = None
    if args.score_limit or args.triage_limit:
        from job_radar.ai import OpenAIProvider
        try:
            try:
                profile = _profile(settings, _database(args, settings))
            except FileNotFoundError:
                if args.score_limit:
                    raise
                profile = {}  # Triage alone falls back to the AGENTS.md target profile.
            if args.score_limit and not any(
                profile.get(key) for key in ("experience", "projects", "education")
            ):
                raise ValueError("Fill the private candidate profile before scoring")
            if settings.openai_api_key:
                provider = OpenAIProvider(
                    settings.openai_api_key, settings.openai_model,
                    timeout_seconds=settings.openai_timeout_seconds,
                    max_retries=settings.openai_max_retries,
                    max_output_tokens=settings.openai_max_output_tokens,
                    max_input_bytes=settings.openai_max_input_bytes,
                    base_url=settings.openai_base_url or None,
                )
        except Exception as error:
            initial_errors.append(f"Scoring configuration: {error_label(error)}")
    if args.telegram and (not settings.telegram_bot_token or not settings.telegram_chat_id):
        initial_errors.append("Telegram configuration missing; run telegram-connect")
    result = daily_cycle(
        _database(args, settings), [*searches, *boards], collector,
        fetch_emails=None if args.no_email else email_fetcher,
        provider=provider, profile=profile, score_limit=args.score_limit,
        telegram=TelegramApiClient(settings.telegram_bot_token)
        if args.telegram and settings.telegram_bot_token and settings.telegram_chat_id else None,
        chat_id=settings.telegram_chat_id, output=Path(args.output),
        import_workbook=Path(args.import_xlsx) if args.import_xlsx else None,
        input_cost_per_million=settings.openai_input_cost_per_million,
        output_cost_per_million=settings.openai_output_cost_per_million,
        on_progress=lambda message: print(message, flush=True),
        initial_errors=initial_errors,
        score_retry_failed=args.score_retry_failed,
        triage_limit=args.triage_limit,
        triage_max_cost_usd=args.triage_max_cost,
        ai_daily_budget_usd=settings.ai_daily_budget_usd,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] != "success":
        raise SystemExit(1)


def _unattended_gmail(settings, missing_message):
    """GMAIL_TOKEN_JSON (serverless) wins; otherwise the local token file. Never prompts."""
    from job_radar.gmail import gmail_service, gmail_service_from_token_json

    if settings.gmail_token_json:
        return gmail_service_from_token_json(settings.gmail_token_json)
    if not settings.token_path.is_file():
        raise RuntimeError(missing_message)
    return gmail_service(settings.credentials_path, settings.token_path, interactive=False)


def _stage(args, settings):
    from dataclasses import replace

    from job_radar.stages import production_deps, run_stage

    if args.database:
        from job_radar.db import database_target, is_postgres_url

        target = database_target(args.database)
        settings = replace(
            settings,
            database_url=target if is_postgres_url(target) else "",
            database_path=Path(settings.database_path if is_postgres_url(target) else target),
        )
    deps = production_deps(settings)
    if args.no_telegram:
        deps.telegram = None
    result = run_stage(args.name, deps, budget_seconds=args.budget)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if result["status"] in {"failed", "busy"}:
        raise SystemExit(1)


def _gmail_token_export(args, settings):
    import sys

    from job_radar.gmail import export_token_json

    path = Path(args.token) if args.token else settings.token_path
    value = export_token_json(path)
    print(
        "WARNING: the next line is a Gmail refresh token (read-only Gmail access). Treat it "
        "as a password: paste it only into the GMAIL_TOKEN_JSON environment variable "
        "(e.g. `job-radar gmail-token-export | vercel env add GMAIL_TOKEN_JSON production`). "
        "Never commit it or share it in chat.",
        file=sys.stderr,
    )
    print(value)


def _telegram_webhook(args, settings):
    from urllib.parse import urlsplit

    from job_radar.telegram import WEBHOOK_ALLOWED_UPDATES as ALLOWED_UPDATES
    from job_radar.telegram import TelegramApiClient

    if not settings.telegram_bot_token:
        raise ValueError("Set TELEGRAM_BOT_TOKEN")
    client = TelegramApiClient(settings.telegram_bot_token)
    if args.command == "telegram-webhook-set":
        url = urlsplit(args.url)
        if url.scheme != "https" or not url.hostname or url.path.rstrip("/") != "/api/telegram":
            raise ValueError("--url must be https://<host>/api/telegram")
        if len(settings.telegram_webhook_secret) < 16:
            raise ValueError("Set TELEGRAM_WEBHOOK_SECRET (16+ chars of A-Z, a-z, 0-9, _ or -)")
        client.set_webhook(
            args.url, settings.telegram_webhook_secret, ALLOWED_UPDATES,
            drop_pending_updates=False,
        )
        print(f"Webhook set to {url.scheme}://{url.hostname}{url.path}; "
              f"allowed updates: {', '.join(ALLOWED_UPDATES)}")
        print("telegram-poll no longer receives updates while a webhook is set.")
        return
    info = client.webhook_info()
    host = urlsplit(info.get("url") or "").hostname or "(none)"
    print(f"Webhook host: {host}")
    print(f"Pending updates: {info.get('pending_update_count', 0)}")
    print(f"Allowed updates: {', '.join(info.get('allowed_updates') or ['default'])}")
    if info.get("last_error_message"):
        print(f"Last error: {info['last_error_message']} (at {info.get('last_error_date')})")


def _load_boards(path, initial_errors, database=None):
    """Company boards for daily; no watchlist file or stored config means no boards."""
    from job_radar.companies import board_sources, load_companies
    from job_radar.errors import error_label
    try:
        if path.exists():
            return board_sources(load_companies(path))
        if database is None:
            return []
        with JobRepository(database) as repository:
            if repository.get_config("companies") is None:
                return []
            return board_sources(load_companies(path, repository=repository))
    except Exception as error:
        initial_errors.append(f"Company configuration: {error_label(error)}")
        return []


def _config_file(path: Path, database: Path | str) -> Path | None:
    """Agent-edited config: the local file, or None to use the database copy.

    On Postgres without a local file the database is authoritative, so agents must
    not create a file that would shadow it.
    """
    return None if isinstance(database, str) and not path.exists() else path


def _ats_verify(args):
    from job_radar.companies import Company
    from job_radar.http import HttpClient
    from job_radar.sources.ats import verify_board
    board = Company(args.name or args.slug, args.ats, args.slug, True, args.instance or "")
    result = verify_board(HttpClient(15, 1, 1), board)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"ATS {result['board']}: status={result['status']}; "
            f"postings={result['total_postings']}; "
            f"vienna_austria_remote_or_unknown={result['relevant_postings']}; "
            f"full_descriptions={result['with_full_description']}"
        )
        for title in result["sample_titles"]:
            print(f"  - {title}")
        for warning in result["warnings"]:
            print(f"  note: {warning}")
        if result["error"]:
            print(f"  error: {result['error']}")
    if not result["ok"]:
        raise SystemExit(1)


def _ai_provider(settings, errors, database=None):
    from job_radar.ai import OpenAIProvider
    from job_radar.errors import error_label

    try:
        profile = _profile(settings, database)
        if not any(profile.get(key) for key in ("experience", "projects", "education")):
            raise ValueError("Fill the private candidate profile before using AI agents")
        if not settings.openai_api_key:
            raise ValueError("OPENAI_API_KEY is not set")
        provider = OpenAIProvider(
            settings.openai_api_key, settings.openai_model,
            timeout_seconds=settings.openai_timeout_seconds,
            max_retries=settings.openai_max_retries,
            max_output_tokens=settings.openai_max_output_tokens,
            max_input_bytes=settings.openai_max_input_bytes,
            base_url=settings.openai_base_url or None,
        )
        return provider, profile
    except Exception as error:
        errors.append(f"AI configuration: {error_label(error)}")
        return None, None


def _crew(args, settings):
    from job_radar.agents.crew import run_crew
    from job_radar.telegram import TelegramApiClient

    print("Starting agent crew...", flush=True)
    errors = []
    database = _database(args, settings)
    provider, profile = (None, None) if args.no_ai else _ai_provider(settings, errors, database)
    telegram = None
    if args.telegram:
        if settings.telegram_bot_token and settings.telegram_chat_id:
            telegram = TelegramApiClient(settings.telegram_bot_token)
        else:
            errors.append("Telegram configuration missing; run telegram-connect")

    def replies():
        from job_radar.agents.inbox import gmail_query
        from job_radar.gmail import fetch_messages

        service = _unattended_gmail(settings, "Authorize Gmail interactively with backfill first")
        return fetch_messages(service, gmail_query(args.inbox_days), limit=args.inbox_limit)

    verifier = None
    if provider is not None:
        from job_radar.agents.scout import default_board_verifier

        verifier = default_board_verifier()

    report = run_crew(
        database, provider=provider, profile=profile, telegram=telegram,
        chat_id=settings.telegram_chat_id, fetch_replies=None if args.no_inbox else replies,
        searches_path=_config_file(Path(args.searches), database), output=Path(args.output),
        writer_limit=args.writer_limit, writer_min_score=args.writer_min_score,
        inbox_limit=args.inbox_limit, coach_force=args.coach_now,
        coach_auto_add=args.coach_auto_add,
        companies_path=_config_file(Path(args.companies), database), verify_board=verifier,
        scout_force=args.scout_now, scout_auto_add=args.scout_auto_add,
        scout_max_new=args.scout_max_new, ai_daily_budget_usd=settings.ai_daily_budget_usd,
        input_cost_per_million=settings.openai_input_cost_per_million,
        output_cost_per_million=settings.openai_output_cost_per_million,
        on_progress=lambda message: print(message, flush=True),
    )
    report["errors"] = errors + report["errors"]
    if errors:
        report["status"] = "partial"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if report["status"] != "success":
        raise SystemExit(1)


def _application_set(args, settings):
    from job_radar.locks import RunLock, run_lock_path
    path = _database(args, settings)
    with JobRepository(path) as repository:
        if repository.is_postgres:
            # Ledger writes are serialized per vacancy in Postgres; no pipeline lease needed.
            result = repository.set_application(
                args.key, args.state, args.request_id, note=args.note
            )
        else:
            with RunLock(run_lock_path(path)):
                result = repository.set_application(
                    args.key, args.state, args.request_id, note=args.note
                )
    print(f"Application status: {result}")


def _backfill(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.gmail import fetch_messages, gmail_service
    from job_radar.pipeline import extract_jobs

    query = args.query or (
        f"newer_than:{args.days}d "
        "(from:jobalerts-noreply@linkedin.com "
        "OR from:donotreply@jobalert.indeed.com)"
    )
    service = gmail_service(settings.credentials_path, settings.token_path)
    messages = list(fetch_messages(service, query, args.limit))
    jobs = extract_jobs(messages)

    print(f"Fetched emails: {len(messages)}")
    print(f"Unique jobs: {len(jobs)}")

    if args.dry_run:
        for job in jobs:
            url = (
                "[sponsored link stored]"
                if job.source_job_id.startswith("sponsored-")
                else job.url
            )
            print(f"[{job.source}] {job.title} | {job.company} | {url}")
        return

    repository = JobRepository(settings.database)
    try:
        inserted, updated = repository.upsert(jobs)
    finally:
        repository.close()
    print(f"Inserted: {inserted}; updated: {updated}")


def _export(args: argparse.Namespace, settings: Settings) -> None:
    repository = JobRepository(settings.database)
    try:
        rows = repository.all(
            args.only,
            require_description=(
                args.require_description and not args.collapse_semantic
            ),
        )
    finally:
        repository.close()
    if args.collapse_semantic:
        rows = collapse_semantic(rows)
        if args.require_description:
            rows = [
                row
                for row in rows
                if row["fetch_status"] in {"success", "snippet_only"}
                and row["description"]
            ]

    output = Path(args.output or f"data/jobs.{args.format}")
    output.parent.mkdir(parents=True, exist_ok=True)

    if args.format == "json":
        output.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        csv_rows = [
            {
                **row,
                "rejection_reasons": json.dumps(
                    row["rejection_reasons"], ensure_ascii=False
                ),
                **(
                    {
                        "alternate_source_urls": json.dumps(
                            row["alternate_source_urls"], ensure_ascii=False
                        )
                    }
                    if "alternate_source_urls" in row
                    else {}
                ),
            }
            for row in rows
        ]
        with output.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(
                file, fieldnames=list(csv_rows[0]) if csv_rows else []
            )
            if csv_rows:
                writer.writeheader()
                writer.writerows(csv_rows)
    print(f"Exported {len(rows)} jobs to {output}")


def _enrich(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.enrichment import enrich_jobs
    from job_radar.http import HttpClient

    repository = JobRepository(settings.database)
    try:
        totals = enrich_jobs(
            repository,
            HttpClient(
                timeout_seconds=settings.enrichment_timeout_seconds,
                rate_limit_seconds=settings.enrichment_rate_limit_seconds,
                retries=settings.enrichment_retries,
            ),
            only=args.only,
            retry_failed=args.retry_failed,
            refresh=getattr(args, "refresh", False),
        )
    finally:
        repository.close()

    print(
        f"Enrichment: success={totals['success']}; "
        f"snippet_only={totals['snippet_only']}; expired={totals['expired']}; "
        f"blocked={totals['blocked']}; empty={totals['empty']}; "
        f"failed={totals['failed']}"
    )


def _enrichment_report(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.enrichment import enrichment_report

    repository = JobRepository(settings.database)
    try:
        rows = enrichment_report(repository, args.only)
    finally:
        repository.close()

    print("source\ttitle\tfetch_status\tfetch_error\thttp_status\tfinal_url")
    for row in rows:
        final_url = str(row["final_url"])
        if "/pagead/" in final_url:
            final_url = "[sponsored link stored]"
        print(
            f"{row['source']}\t{row['title']}\t{row['fetch_status']}\t"
            f"{row['fetch_error']}\t{row['http_status'] or ''}\t{final_url}"
        )


def _score(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.ai import OpenAIProvider
    from job_radar.candidate import candidate_profile_hash
    from job_radar.matching import (
        SCORE_PROMPT_VERSION,
        score_cache_key,
        score_jobs,
        scoring_candidates,
    )

    profile = _profile(settings)
    repository = JobRepository(settings.database)
    try:
        if args.dry_run:
            profile_hash = candidate_profile_hash(profile)
            only = None if args.all_active else args.only
            candidates = scoring_candidates(repository, only)
            if args.retry_failed:
                candidates = [
                    vacancy
                    for vacancy in candidates
                    if repository.failed_job_score(
                        str(vacancy["semantic_key"]),
                        profile_hash,
                        str(vacancy["description_hash"]),
                        SCORE_PROMPT_VERSION,
                        settings.openai_model,
                    )
                    and not repository.reusable_job_score(
                        str(vacancy["semantic_key"]),
                        profile_hash,
                        str(vacancy["description_hash"]),
                        SCORE_PROMPT_VERSION,
                        settings.openai_model,
                    )
                ]
            if args.limit is not None:
                candidates = candidates[: args.limit]
            for vacancy in candidates:
                cache_key = score_cache_key(
                    str(vacancy["semantic_key"]),
                    profile_hash,
                    str(vacancy["description_hash"]),
                    SCORE_PROMPT_VERSION,
                    settings.openai_model,
                )
                cached = repository.cached_job_score(cache_key)
                reusable = repository.reusable_job_score(
                    str(vacancy["semantic_key"]),
                    profile_hash,
                    str(vacancy["description_hash"]),
                    SCORE_PROMPT_VERSION,
                    settings.openai_model,
                )
                confidence = (
                    "provisional"
                    if vacancy["provisional"]
                    else "final"
                )
                print(
                    f"[{vacancy['screening_status']}] {vacancy['title']} | "
                    f"{vacancy['company']} | {confidence} | "
                    f"cache={'hit' if (cached and cached['score_status'] == 'success') or reusable else 'miss'}"
                )
            print(f"Dry run candidates: {len(candidates)}")
            return

        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required for scoring")
        summary = score_jobs(
            repository,
            OpenAIProvider(
                api_key=settings.openai_api_key,
                model=settings.openai_model,
                base_url=settings.openai_base_url or None,
            ),
            profile,
            only=None if args.all_active else args.only,
            limit=args.limit,
            retry_failed=args.retry_failed,
            input_cost_per_million=settings.openai_input_cost_per_million,
            output_cost_per_million=settings.openai_output_cost_per_million,
        )
    finally:
        repository.close()

    print(
        f"Scoring: scored={summary.scored}; cached={summary.cached}; "
        f"failed={summary.failed}; skipped={summary.skipped}; "
        f"estimated_cost_usd={summary.estimated_cost_usd:.6f}"
    )


def _draft(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.ai import OpenAIProvider
    from job_radar.matching import draft_jobs

    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is required for draft generation")
    recommendations = {
        value.strip()
        for value in args.recommendation.split(",")
        if value.strip()
    }
    allowed = {"strong_apply", "apply", "review", "skip"}
    if not recommendations or not recommendations <= allowed:
        raise ValueError(
            "--recommendation must contain comma-separated values from "
            "strong_apply,apply,review,skip"
        )

    repository = JobRepository(settings.database)
    try:
        summary = draft_jobs(
            repository,
            OpenAIProvider(
                api_key=settings.openai_api_key,
                model=settings.openai_model,
                base_url=settings.openai_base_url or None,
            ),
            _profile(settings),
            recommendations=recommendations,
            retry_failed=args.retry_failed,
            limit=args.limit,
            input_cost_per_million=settings.openai_input_cost_per_million,
            output_cost_per_million=settings.openai_output_cost_per_million,
        )
    finally:
        repository.close()

    print(
        f"Drafting: ready={summary.ready}; cached={summary.cached}; "
        f"failed={summary.failed}; not_applicable={summary.not_applicable}; "
        f"estimated_cost_usd={summary.estimated_cost_usd:.6f}"
    )


def _application_report(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.matching import application_queue

    profile_hash = candidate_profile_hash(
        _profile(settings)
    )
    repository = JobRepository(settings.database)
    try:
        rows = application_queue(
            repository,
            all_active=args.all_active,
            profile_hash=profile_hash,
            model=settings.openai_model,
        )
    finally:
        repository.close()

    if args.format == "json":
        output = Path(args.output or "data/application_queue.json")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"Exported {len(rows)} application queue items to {output}")
        return

    print(
        "state\tscore_status\tdraft_status\tscore\trecommendation\t"
        "confidence\tprovisional\ttitle\tcompany\tmodel"
    )
    for row in rows:
        print(
            f"{row['vacancy_state']}\t{row['score_status']}\t"
            f"{row['draft_status']}\t{row.get('match_score', '')}\t"
            f"{row.get('recommendation', '')}\t"
            f"{row.get('score_confidence', '')}\t"
            f"{str(row['provisional']).lower()}\t"
            f"{row['title']}\t{row['company']}\t{row['model']}"
        )


def _funnel_report(settings: Settings) -> None:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.matching import funnel_counts

    profile_hash = candidate_profile_hash(
        _profile(settings)
    )
    repository = JobRepository(settings.database)
    try:
        counts = funnel_counts(
            repository,
            profile_hash=profile_hash,
            model=settings.openai_model,
        )
    finally:
        repository.close()

    for key in (
        "source_jobs",
        "semantic_vacancies",
        "eligible",
        "review",
        "rejected",
        "expired",
        "enriched_full",
        "snippet_only",
        "scored",
        "score_failed",
        "draft_ready",
        "draft_failed",
        "estimated_api_cost",
    ):
        print(f"{key}: {counts[key]}")


def _telegram_preview(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.telegram import preview_cards

    profile_hash = candidate_profile_hash(
        _profile(settings)
    )
    repository = JobRepository(settings.database)
    try:
        cards = preview_cards(
            repository,
            args.limit,
            profile_hash,
            settings.openai_model,
        )
    finally:
        repository.close()

    for index, card in enumerate(cards, start=1):
        if index > 1:
            print("\n" + "-" * 60 + "\n")
        print(card)
    print(f"\nPreviewed: {len(cards)}")


def _telegram_send(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.telegram import TelegramApiClient, send_cards

    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required"
        )
    limit = None if args.all else args.limit
    profile_hash = candidate_profile_hash(
        _profile(settings)
    )
    repository = JobRepository(settings.database)
    try:
        summary = send_cards(
            repository,
            TelegramApiClient(settings.telegram_bot_token),
            settings.telegram_chat_id,
            limit=limit,
            force=args.force,
            profile_hash=profile_hash,
            model=settings.openai_model,
        )
    finally:
        repository.close()
    print(
        f"Telegram: sent={summary.sent}; "
        f"skipped_delivered={summary.skipped_delivered}; failed={summary.failed}"
    )


def _telegram_poll(settings: Settings) -> None:
    from job_radar.candidate import candidate_profile_hash
    from job_radar.telegram import TelegramApiClient, poll_callbacks

    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required"
        )
    repository = JobRepository(settings.database)
    profile_hash = candidate_profile_hash(
        _profile(settings)
    )
    try:
        poll_callbacks(
            repository,
            TelegramApiClient(settings.telegram_bot_token),
            settings.telegram_chat_id,
            profile_hash,
            settings.openai_model,
        )
    except KeyboardInterrupt:
        print("Telegram polling stopped")
    finally:
        repository.close()


def _screen(settings: Settings) -> None:
    repository = JobRepository(settings.database)
    try:
        counts = repository.screen_all()
    finally:
        repository.close()

    total = sum(counts.values())
    print(
        f"Screened: {total}; eligible: {counts['eligible']}; "
        f"review: {counts['review']}; rejected: {counts['rejected']}"
    )


def _stats(settings: Settings) -> None:
    repository = JobRepository(settings.database)
    try:
        rows = repository.stats()
    finally:
        repository.close()
    total = sum(int(row["count"]) for row in rows)
    print(f"Total: {total}")
    for row in rows:
        print(f"{row['source']}: {row['count']}")


def _run(args: argparse.Namespace, settings: Settings) -> None:
    from job_radar.ai import OpenAIProvider
    from job_radar.gmail import fetch_messages, gmail_service
    from job_radar.http import HttpClient
    from job_radar.runner import (
        RunAlreadyActiveError,
        RunDependencies,
        RunOptions,
        run_pipeline,
    )
    from job_radar.telegram import TelegramApiClient

    def gmail_fetcher(days: int):
        query = (
            f"newer_than:{days}d "
            "(from:jobalerts-noreply@linkedin.com "
            "OR from:donotreply@jobalert.indeed.com)"
        )
        service = gmail_service(settings.credentials_path, settings.token_path)
        return fetch_messages(service, query)

    provider = (
        OpenAIProvider(
            settings.openai_api_key, settings.openai_model,
            base_url=settings.openai_base_url or None,
        )
        if settings.openai_api_key and not args.dry_run
        else None
    )
    telegram = (
        TelegramApiClient(settings.telegram_bot_token)
        if settings.telegram_bot_token
        and not args.no_telegram
        and not args.dry_run
        else None
    )
    dependencies = RunDependencies(
        fetch_messages=gmail_fetcher,
        http_client=HttpClient(
            timeout_seconds=settings.enrichment_timeout_seconds,
            rate_limit_seconds=settings.enrichment_rate_limit_seconds,
            retries=settings.enrichment_retries,
        ),
        profile=_profile(settings),
        ai_provider=provider,
        telegram_transport=telegram,
        telegram_chat_id=settings.telegram_chat_id,
        input_cost_per_million=settings.openai_input_cost_per_million,
        output_cost_per_million=settings.openai_output_cost_per_million,
    )
    try:
        report = run_pipeline(
            settings.database,
            RunOptions(args.days, args.dry_run, args.no_telegram),
            dependencies,
        )
    except RunAlreadyActiveError as error:
        raise SystemExit(str(error)) from error

    counts = report.counts
    print(
        f"Run {report.run_id} {report.status}: emails={counts['emails']}; "
        f"new={counts['inserted']}; changed={counts['changed']}; "
        f"screened={counts['screened']}; semantic={counts['semantic']}; "
        f"enriched={counts['enriched']}; scored={counts['scored']}; "
        f"score_cache_hits={counts['score_cache_hits']}; "
        f"drafts={counts['drafts']}; draft_cache_hits={counts['draft_cache_hits']}; "
        f"telegram={counts['telegram_sent']}; failed={counts['failed']}; "
        f"estimated_cost_usd={report.estimated_cost_usd:.6f}"
    )


DATABASE_HELP = (
    f"SQLite path or postgres:// URL; default: DATABASE_URL, else {DEFAULT_RUN_DATABASE}"
)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="job-radar",
        description="Incremental email-first vacancy pipeline and application queue.",
    )
    commands = root.add_subparsers(dest="command", required=True)

    scrape = commands.add_parser("scrape", help="Probe one public search page into JSON")
    scrape.add_argument("--source", choices=("karriere", "linkedin"))
    scrape.add_argument("--url", help="Paste a public filtered search URL; source is detected")
    scrape.add_argument("--query", default="python")
    scrape.add_argument("--location", help="Default: wien / Vienna, Austria for LinkedIn")
    scrape.add_argument("--transport", choices=("playwright", "http"), default="playwright")
    scrape.add_argument("--limit", type=int, choices=range(1, 101), default=5, metavar="1..100")
    scrape.add_argument("--pages", type=int, choices=range(1,11), default=1, metavar="1..10")
    scrape.add_argument("--details", type=int, choices=range(26), default=0, metavar="0..25")
    scrape.add_argument("--headed", action="store_true", help="Show the Playwright browser")
    scrape.add_argument("--output", help="Default: outputs/<source>-probe/jobs.json")

    search_add = commands.add_parser("search-add", help="Save a filtered search URL")
    search_add.add_argument("url")
    search_add.add_argument("--name", required=True)
    search_add.add_argument("--file", default="data/searches.yaml")
    for name in ("telegram-connect", "telegram-check"):
        connection = commands.add_parser(name)
        connection.add_argument("--test-message", action="store_true")
    daily = commands.add_parser("daily", help="Collect saved searches and optional email into a test DB")
    daily.add_argument("--searches", default="data/searches.yaml")
    daily.add_argument("--database", help=DATABASE_HELP)
    daily.add_argument("--output", default="outputs/daily")
    daily.add_argument("--transport", choices=("playwright", "http"), default="playwright")
    daily.add_argument("--pages", type=int, choices=range(1,11), default=2, metavar="1..10")
    daily.add_argument("--limit", type=int, choices=range(1,501), default=25, metavar="1..500")
    daily.add_argument("--details", type=int, choices=range(26), default=5, metavar="0..25")
    daily.add_argument("--email-limit", type=int, choices=range(1,1001), default=100, metavar="1..1000")
    daily.add_argument("--no-email", action="store_true")
    daily.add_argument("--score-limit", type=int, choices=range(26), default=0, metavar="0..25")
    daily.add_argument("--score-retry-failed", action="store_true",
                       help="Retry failed scores only; same paid-call limit applies")
    daily.add_argument("--triage-limit", type=int, choices=range(51), default=0, metavar="0..50",
                       help="AI triage of at most N review vacancies with full descriptions")
    daily.add_argument("--triage-max-cost", type=float, default=0.05,
                       help="Per-run triage cost cap in USD (default 0.05)")
    daily.add_argument("--telegram", action="store_true", help="Send a daily digest to the configured chat")
    daily.add_argument("--import-xlsx", help="Import explicit status edits before collection")
    daily.add_argument("--companies", default="data/companies.yaml",
                       help="Company ATS board watchlist; a missing file means no boards")
    ats_verify = commands.add_parser("ats-verify", help="Probe one company ATS job board")
    ats_verify.add_argument("--ats", required=True, choices=(
        "greenhouse", "lever", "ashby", "smartrecruiters", "recruitee", "personio"))
    ats_verify.add_argument("--slug", required=True)
    ats_verify.add_argument("--instance", choices=("eu",), help="Lever EU instance")
    ats_verify.add_argument("--name", help="Display name (default: slug)")
    ats_verify.add_argument("--json", action="store_true", help="Print the full JSON summary")
    crew = commands.add_parser("crew", help="Run AI agents: writer, inbox, coach, scout")
    crew.add_argument("--database", help=DATABASE_HELP)
    crew.add_argument("--searches", default="data/searches.yaml")
    crew.add_argument("--output", default="outputs/daily")
    crew.add_argument("--writer-limit", type=int, choices=range(11), default=3, metavar="0..10")
    crew.add_argument("--writer-min-score", type=int, choices=range(101), default=60,
                      metavar="0..100")
    crew.add_argument("--inbox-days", type=int, choices=range(1, 31), default=3, metavar="1..30")
    crew.add_argument("--inbox-limit", type=int, choices=range(1, 201), default=50,
                      metavar="1..200")
    crew.add_argument("--no-inbox", action="store_true")
    crew.add_argument("--no-ai", action="store_true", help="Rule-only agents, no paid calls")
    crew.add_argument("--coach-now", action="store_true", help="Run the weekly coach now")
    crew.add_argument("--coach-auto-add", action="store_true",
                      help="Let the coach add suggested searches to the searches file")
    crew.add_argument("--companies", default="data/companies.yaml",
                      help="Company ATS watchlist the scout may extend")
    crew.add_argument("--scout-now", action="store_true", help="Run the weekly scout now")
    crew.add_argument("--scout-auto-add", action="store_true",
                      help="Let the scout append verified boards to the companies file")
    crew.add_argument("--scout-max-new", type=int, choices=range(1, 11), default=5,
                      metavar="1..10")
    crew.add_argument("--telegram", action="store_true")
    application = commands.add_parser("application-set")
    application.add_argument("key")
    application.add_argument("state")
    application.add_argument("--request-id", required=True)
    application.add_argument("--note", default="")
    application.add_argument("--database", help=DATABASE_HELP)

    for name, help_text in (
        ("config-push", "Store a private YAML config (profile/searches/companies) in the database"),
        ("config-show", "Show stored config structure (keys and counts only)"),
    ):
        config = commands.add_parser(name, help=help_text)
        config.add_argument("--kind", choices=CONFIG_KINDS, required=True)
        if name == "config-push":
            config.add_argument("--file", required=True)
        config.add_argument("--database", help=DATABASE_HELP)

    stage = commands.add_parser(
        "stage", help="Run one serverless stage locally (same code as /api/cron/<stage>)"
    )
    stage.add_argument("name", choices=("collect", "screen", "score", "crew", "digest",
                                        "maintenance"))
    stage.add_argument("--database", help=DATABASE_HELP)
    stage.add_argument("--budget", type=float, help="Time budget in seconds (default 240)")
    stage.add_argument("--no-telegram", action="store_true", help="Preview only; send nothing")
    token_export = commands.add_parser(
        "gmail-token-export",
        help="Print the local Gmail token as a GMAIL_TOKEN_JSON value (stdout only)",
    )
    token_export.add_argument("--token", help="Token file (default: JOB_RADAR_TOKEN)")
    webhook_set = commands.add_parser(
        "telegram-webhook-set", help="Point the bot's webhook at /api/telegram"
    )
    webhook_set.add_argument("--url", required=True, help="https://<host>/api/telegram")
    commands.add_parser("telegram-webhook-info", help="Show webhook host, backlog and last error")

    backfill = commands.add_parser("backfill")
    backfill.add_argument("--days", type=int, default=10)
    backfill.add_argument("--query")
    backfill.add_argument("--limit", type=int)
    backfill.add_argument("--dry-run", action="store_true")

    export = commands.add_parser("export")
    export.add_argument("--format", choices=("json", "csv"), default="json")
    export.add_argument("--output")
    export.add_argument("--only", choices=("eligible", "review", "rejected"))
    export.add_argument("--collapse-semantic", action="store_true")
    export.add_argument("--require-description", action="store_true")

    enrich = commands.add_parser("enrich")
    enrich.add_argument("--only", choices=("eligible", "review"))
    enrich.add_argument("--retry-failed", action="store_true")
    enrich.add_argument("--refresh", action="store_true")
    report = commands.add_parser("enrichment-report")
    report.add_argument("--only", choices=("eligible", "review"), default="eligible")
    score = commands.add_parser("score")
    score_scope = score.add_mutually_exclusive_group()
    score_scope.add_argument("--only", choices=("eligible", "review"))
    score_scope.add_argument("--all-active", action="store_true")
    score.add_argument("--retry-failed", action="store_true")
    score.add_argument("--limit", type=int)
    score.add_argument("--dry-run", action="store_true")
    draft = commands.add_parser("draft")
    draft.add_argument(
        "--recommendation",
        default="strong_apply,apply,review",
    )
    draft.add_argument("--retry-failed", action="store_true")
    draft.add_argument("--limit", type=int)
    application_report = commands.add_parser("application-report")
    application_report.add_argument(
        "--format", choices=("table", "json"), default="table"
    )
    application_report.add_argument("--output")
    application_report.add_argument("--all-active", action="store_true")
    commands.add_parser("funnel-report", help="Show current pipeline funnel counts")
    telegram_preview = commands.add_parser("telegram-preview")
    telegram_preview.add_argument("--limit", type=int, default=3)
    telegram_send = commands.add_parser("telegram-send")
    telegram_send_scope = telegram_send.add_mutually_exclusive_group()
    telegram_send_scope.add_argument("--limit", type=int, default=3)
    telegram_send_scope.add_argument("--all", action="store_true")
    telegram_send.add_argument("--force", action="store_true")
    commands.add_parser("telegram-poll", help="Poll Telegram callback actions")
    commands.add_parser("screen")
    commands.add_parser("stats")
    run = commands.add_parser(
        "run",
        help="Run ingestion through Telegram for new or incomplete vacancies",
    )
    run.add_argument("--days", type=int, default=2)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--no-telegram", action="store_true")
    return root


def main() -> None:
    import os
    os.umask(0o077)
    args = parser().parse_args()
    settings = Settings.from_env()

    if args.command == "search-add":
        _search_add(args)
    elif args.command in {"telegram-connect", "telegram-check"}:
        _telegram_connect(args, settings)
    elif args.command == "daily":
        _daily(args, settings)
    elif args.command == "crew":
        _crew(args, settings)
    elif args.command == "application-set":
        _application_set(args, settings)
    elif args.command == "stage":
        _stage(args, settings)
    elif args.command == "gmail-token-export":
        _gmail_token_export(args, settings)
    elif args.command in {"telegram-webhook-set", "telegram-webhook-info"}:
        _telegram_webhook(args, settings)
    elif args.command == "config-push":
        _config_push(args, settings)
    elif args.command == "config-show":
        _config_show(args, settings)
    elif args.command == "scrape":
        _scrape(args)
    elif args.command == "ats-verify":
        _ats_verify(args)
    elif args.command == "backfill":
        _backfill(args, settings)
    elif args.command == "export":
        _export(args, settings)
    elif args.command == "enrich":
        _enrich(args, settings)
    elif args.command == "enrichment-report":
        _enrichment_report(args, settings)
    elif args.command == "score":
        _score(args, settings)
    elif args.command == "draft":
        _draft(args, settings)
    elif args.command == "application-report":
        _application_report(args, settings)
    elif args.command == "funnel-report":
        _funnel_report(settings)
    elif args.command == "telegram-preview":
        _telegram_preview(args, settings)
    elif args.command == "telegram-send":
        _telegram_send(args, settings)
    elif args.command == "telegram-poll":
        _telegram_poll(settings)
    elif args.command == "screen":
        _screen(settings)
    elif args.command == "stats":
        _stats(settings)
    elif args.command == "run":
        _run(args, settings)


if __name__ == "__main__":
    main()
