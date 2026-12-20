"""Application configuration loaded from environment variables."""

from dataclasses import dataclass
import os

from dotenv import load_dotenv

# Load variables from a local .env file if present (no-op in production where env vars are injected).
load_dotenv()


REMINDER_START_HOUR_IST = 18
FINAL_CALL_HOUR_IST = 22
REMINDER_INTERVAL_MINUTES = 60
ROLLOVER_HOUR_IST = 0
ROLLOVER_MINUTE_IST = 5


@dataclass(frozen=True)
class Settings:
    """Validated runtime configuration for the bot and API server."""

    telegram_bot_token: str
    database_url: str
    cron_secret: str
    tick_secret: str
    webhook_base_url: str
    webhook_secret: str
    public_url: str
    admin_password: str
    session_secret: str
    admin_chat_id: int | None


def _parse_optional_chat_id(raw: str) -> int | None:
    """Parse an optional numeric Telegram chat ID safely, returning None if blank or invalid."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        val = int(cleaned)
    except ValueError:
        return None
    return val if val != 0 else None


def load_settings() -> Settings:
    """Load and validate required environment variables, failing clearly if any are missing."""
    telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    database_url = os.getenv("DATABASE_URL", "").strip()
    cron_secret = os.getenv("CRON_SECRET", "").strip()
    webhook_base_url = os.getenv("WEBHOOK_BASE_URL", "").strip()
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    public_url = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    session_secret = os.getenv("SESSION_SECRET", "").strip()
    admin_chat_id = _parse_optional_chat_id(os.getenv("ADMIN_CHAT_ID", ""))

    missing: list[str] = []
    if not telegram_bot_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not database_url:
        missing.append("DATABASE_URL")

    if missing:
        missing_list = ", ".join(missing)
        raise RuntimeError(
            f"Missing required environment variable(s): {missing_list}. "
            "Copy .env.example to .env and fill in the required values."
        )

    return Settings(
        telegram_bot_token=telegram_bot_token,
        database_url=database_url,
        cron_secret=cron_secret,
        tick_secret=cron_secret,
        webhook_base_url=webhook_base_url,
        webhook_secret=webhook_secret,
        public_url=public_url,
        admin_password=admin_password,
        session_secret=session_secret,
        admin_chat_id=admin_chat_id,
    )


settings = load_settings()
TICK_SECRET = settings.tick_secret
WEBHOOK_SECRET = settings.webhook_secret
PUBLIC_URL = settings.public_url
ADMIN_PASSWORD = settings.admin_password
SESSION_SECRET = settings.session_secret
ADMIN_CHAT_ID = settings.admin_chat_id
