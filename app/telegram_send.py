"""Synchronous Telegram Bot API sendMessage helper."""

import logging
from typing import Literal

import requests

from app.config import settings

logger = logging.getLogger(__name__)

TELEGRAM_SEND_TIMEOUT_SECONDS = 10


def send_message(chat_id: int, text: str) -> Literal["ok", "forbidden", "error"]:
    """Send a Telegram message via HTTP POST without raising or leaking the bot token."""
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": text},
            timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning(
            "Telegram sendMessage failed for chat_id=%s (%s)",
            chat_id,
            type(exc).__name__,
        )
        return "error"
    except Exception as exc:
        logger.warning(
            "Telegram sendMessage unexpected error for chat_id=%s (%s)",
            chat_id,
            type(exc).__name__,
        )
        return "error"

    if resp.status_code == 403:
        return "forbidden"

    if resp.status_code != 200:
        logger.warning(
            "Telegram sendMessage HTTP %s for chat_id=%s",
            resp.status_code,
            chat_id,
        )
        return "error"

    try:
        payload = resp.json()
    except ValueError:
        logger.warning("Telegram sendMessage invalid JSON for chat_id=%s", chat_id)
        return "error"

    if not isinstance(payload, dict) or not payload.get("ok"):
        logger.warning("Telegram sendMessage returned ok=false for chat_id=%s", chat_id)
        return "error"

    return "ok"
