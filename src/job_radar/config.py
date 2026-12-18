import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from job_radar.db import is_postgres_url


@dataclass(frozen=True, slots=True)
class Settings:
    database_path: Path
    credentials_path: Path
    token_path: Path
    enrichment_timeout_seconds: float = 15.0
    enrichment_rate_limit_seconds: float = 1.0
    enrichment_retries: int = 2
    candidate_profile_path: Path = Path("data/candidate_profile.yaml")
    openai_api_key: str = ""
    openai_model: str = "gpt-5.4-nano"
    openai_input_cost_per_million: float = 0.20
    openai_output_cost_per_million: float = 1.25
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    openai_timeout_seconds: float = 30
    openai_max_retries: int = 0
    openai_max_output_tokens: int = 1200
    openai_max_input_bytes: int = 48000
    # Optional OpenAI-compatible endpoint, e.g. Vercel AI Gateway; empty = api.openai.com.
    openai_base_url: str = ""
    # Hard daily AI spend limit across daily/crew agents; None = no extra limit.
    ai_daily_budget_usd: float | None = None
    database_url: str = ""
    # Serverless (Vercel) operation; secrets come only from the environment.
    gmail_token_json: str = ""
    cron_secret: str = ""
    telegram_webhook_secret: str = ""
    export_signing_key: str = ""
    public_base_url: str = ""

    @property
    def database(self) -> Path | str:
        """Postgres URL when DATABASE_URL is set, otherwise the SQLite path."""
        return self.database_url or self.database_path

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(".env", override=False)
        load_dotenv("data/.env", override=False)
        database = os.getenv("JOB_RADAR_DB", "data/jobs.db")
        database_url = os.getenv("DATABASE_URL", "").strip()
        if is_postgres_url(database):
            database_url, database = database_url or database.strip(), "data/jobs.db"
        if database_url and not is_postgres_url(database_url):
            raise ValueError("DATABASE_URL must start with postgres:// or postgresql://")
        return cls(
            database_url=database_url,
            database_path=Path(database),
            credentials_path=Path(
                os.getenv("JOB_RADAR_CREDENTIALS", "secrets/credentials.json")
            ),
            token_path=Path(os.getenv("JOB_RADAR_TOKEN", "secrets/token.json")),
            enrichment_timeout_seconds=float(
                os.getenv("JOB_RADAR_ENRICH_TIMEOUT", "15")
            ),
            enrichment_rate_limit_seconds=float(
                os.getenv("JOB_RADAR_ENRICH_RATE_LIMIT", "1")
            ),
            enrichment_retries=int(os.getenv("JOB_RADAR_ENRICH_RETRIES", "2")),
            candidate_profile_path=Path(
                os.getenv(
                    "JOB_RADAR_CANDIDATE_PROFILE",
                    "data/candidate_profile.yaml",
                )
            ),
            openai_api_key=os.getenv("OPENAI_API_KEY", ""),
            openai_model=os.getenv("OPENAI_MODEL", "gpt-5.4-nano"),
            openai_input_cost_per_million=float(
                os.getenv("OPENAI_INPUT_COST_PER_MILLION", "0.20")
            ),
            openai_output_cost_per_million=float(
                os.getenv("OPENAI_OUTPUT_COST_PER_MILLION", "1.25")
            ),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            openai_timeout_seconds=float(os.getenv("OPENAI_TIMEOUT_SECONDS", "30")),
            openai_max_retries=int(os.getenv("OPENAI_MAX_RETRIES", "0")),
            openai_max_output_tokens=int(os.getenv("OPENAI_MAX_OUTPUT_TOKENS", "1200")),
            openai_max_input_bytes=int(os.getenv("OPENAI_MAX_INPUT_BYTES", "48000")),
            openai_base_url=os.getenv("OPENAI_BASE_URL", "").strip(),
            ai_daily_budget_usd=_optional_float(os.getenv("AI_DAILY_BUDGET_USD", "")),
            gmail_token_json=os.getenv("GMAIL_TOKEN_JSON", "").strip(),
            cron_secret=os.getenv("CRON_SECRET", "").strip(),
            telegram_webhook_secret=os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip(),
            export_signing_key=os.getenv("EXPORT_SIGNING_KEY", "").strip(),
            public_base_url=os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/"),
        )


def _optional_float(value: str) -> float | None:
    value = value.strip()
    if not value:
        return None
    number = float(value)
    if number < 0:
        raise ValueError("AI_DAILY_BUDGET_USD must not be negative")
    return number
