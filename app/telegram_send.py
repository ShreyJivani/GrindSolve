"""Synchronous Telegram Bot API sendMessage helper."""

import logging
from typing import Any, Literal

import requests

from app.config import settings

logger = logging.getLogger(__name__)

TELEGRAM_SEND_TIMEOUT_SECONDS = 10


def _notify_tg_result(res: str, track_admin_alert: bool) -> None:
    if not track_admin_alert or res == "forbidden":
        return
    try:
        from app.admin_alerts import record_tg_send_result

        record_tg_send_result(res)
    except Exception:
        pass


def send_message(
    chat_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = "HTML",
    track_admin_alert: bool = True,
) -> Literal["ok", "forbidden", "error"]:
    """Send a Telegram message via HTTP POST without raising or leaking the bot token."""
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup

    try:
        resp = requests.post(
            url,
            json=payload,
            timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning(
            "Telegram sendMessage failed for chat_id=%s (%s)",
            chat_id,
            type(exc).__name__,
        )
        _notify_tg_result("error", track_admin_alert)
        return "error"
    except Exception as exc:
        logger.warning(
            "Telegram sendMessage unexpected error for chat_id=%s (%s)",
            chat_id,
            type(exc).__name__,
        )
        _notify_tg_result("error", track_admin_alert)
        return "error"

    if resp.status_code == 403:
        return "forbidden"

    if resp.status_code != 200:
        logger.warning(
            "Telegram sendMessage HTTP %s for chat_id=%s",
            resp.status_code,
            chat_id,
        )
        _notify_tg_result("error", track_admin_alert)
        return "error"

    try:
        payload = resp.json()
    except ValueError:
        logger.warning("Telegram sendMessage invalid JSON for chat_id=%s", chat_id)
        _notify_tg_result("error", track_admin_alert)
        return "error"

    if not isinstance(payload, dict) or not payload.get("ok"):
        logger.warning("Telegram sendMessage returned ok=false for chat_id=%s", chat_id)
        _notify_tg_result("error", track_admin_alert)
        return "error"

    _notify_tg_result("ok", track_admin_alert)
    return "ok"
