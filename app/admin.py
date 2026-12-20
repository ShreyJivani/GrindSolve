"""Private admin panel authentication, session management, and /api/admin/* routes."""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.admin_alerts import get_system_status
import app.config as app_config
from app.database import SessionLocal, run_with_db_retry
from app.models import ContestAlert, DailyLog, SolvedProblem, User
from app.telegram_send import send_message
from app.timeutils import IST, today_ist
from app.user_settings import (
    ALLOWED_INTERVALS,
    DAILY_TARGET_MAX,
    DAILY_TARGET_MIN,
    FINAL_CALL_MAX,
    FINAL_CALL_MIN,
    MIN_RATING_MAX,
    MIN_RATING_MIN,
    REMINDER_START_MAX,
    REMINDER_START_MIN,
    STEP_MINUTES,
    _is_strict_int,
    format_minute,
)

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "gs_admin_session"
SESSION_TTL_SECONDS = 12 * 60 * 60  # 12 hours
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 15 * 60  # 15 minutes
MAX_STREAK_VALUE = 10000
_MAX_TOKEN_LEN = 1024
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,24}\Z")
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):([0-5]\d)\Z")

_ALLOWED_PATCH_FIELDS = frozenset(
    {
        "min_rating",
        "daily_target",
        "reminder_start_time",
        "reminder_interval_minutes",
        "final_call_time",
        "buddy_chat_id",
        "count_repeats",
        "count_attempts",
        "is_active",
        "current_streak",
        "longest_streak",
    }
)

BASE_DIR = Path(__file__).resolve().parent.parent
ADMIN_STATIC_DIR = BASE_DIR / "static" / "admin"

_rate_lock = threading.Lock()
_failed_logins: dict[str, list[float]] = {}

page_router = APIRouter()


def _get_admin_secrets() -> tuple[str, str] | None:
    """Return (ADMIN_PASSWORD, SESSION_SECRET) if both are configured, else None."""
    admin_password = (app_config.ADMIN_PASSWORD or "").strip()
    session_secret = (app_config.SESSION_SECRET or "").strip()
    if not admin_password or not session_secret:
        return None
    return admin_password, session_secret


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def _sign_session(session_secret: str) -> str:
    """Create an HMAC-SHA256 signed session cookie expiring after 12 hours."""
    now = int(time.time())
    payload = {
        "sub": "admin",
        "iat": now,
        "exp": now + SESSION_TTL_SECONDS,
        "nonce": secrets.token_hex(8),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(
        session_secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def _verify_session_token(token: str | None, session_secret: str) -> bool:
    """Verify HMAC signature and expiry of a signed session cookie in constant time."""
    if not token or not isinstance(token, str) or len(token) > _MAX_TOKEN_LEN:
        return False
    parts = token.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False
    payload_b64, sig_b64 = parts
    expected_sig = hmac.new(
        session_secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    expected_b64 = _b64url_encode(expected_sig)
    if not hmac.compare_digest(sig_b64, expected_b64):
        return False
    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return False
    if not isinstance(payload, dict) or payload.get("sub") != "admin":
        return False
    exp = payload.get("exp")
    if not _is_strict_int(exp):
        return False
    return int(time.time()) < exp


def _client_ip(request: Request) -> str:
    """Extract client IP using rightmost X-Forwarded-For entry (proxy-appended) or socket host."""
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _prune_failed_attempts(ip: str, now: float) -> list[float]:
    cutoff = now - LOGIN_WINDOW_SECONDS
    recent = [ts for ts in _failed_logins.get(ip, []) if ts > cutoff]
    if recent:
        _failed_logins[ip] = recent
    else:
        _failed_logins.pop(ip, None)
    return recent


def _is_login_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    with _rate_lock:
        return len(_prune_failed_attempts(ip, now)) >= LOGIN_MAX_FAILURES


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    with _rate_lock:
        if len(_failed_logins) > 1000:
            cutoff = now - LOGIN_WINDOW_SECONDS
            stale_ips = [k for k, vals in _failed_logins.items() if not any(t > cutoff for t in vals)]
            for k in stale_ips:
                _failed_logins.pop(k, None)
        recent = _prune_failed_attempts(ip, now)
        recent.append(now)
        _failed_logins[ip] = recent


def _clear_login_failures(ip: str) -> None:
    with _rate_lock:
        _failed_logins.pop(ip, None)


def require_admin_session(request: Request) -> str:
    """Shared FastAPI dependency protecting all /api/admin/* endpoints."""
    creds = _get_admin_secrets()
    if creds is None:
        raise HTTPException(status_code=503, detail="Admin panel is not configured.")
    _, session_secret = creds
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not _verify_session_token(token, session_secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return "admin"


api_router = APIRouter(
    prefix="/api/admin",
    dependencies=[Depends(require_admin_session)],
)


def _format_ist_iso(dt: Any) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST).isoformat()
    return dt.astimezone(IST).isoformat()


def _parse_hhmm(raw: Any, label: str) -> tuple[int | None, str | None]:
    if not isinstance(raw, str):
        return None, f"{label} must be a string in HH:MM format."
    cleaned = raw.strip()
    if not _HHMM_RE.fullmatch(cleaned):
        return None, f"{label} must be in 24-hour HH:MM format (e.g. 18:00)."
    hh_str, mm_str = cleaned.split(":", 1)
    return int(hh_str) * 60 + int(mm_str), None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _serialize_user_detail(
    user: User,
    *,
    today_log: DailyLog | None,
    last_solved_at: Any,
    total_solved: int,
) -> dict[str, Any]:
    start_min = 1080 if user.reminder_start_minute is None else int(user.reminder_start_minute)
    final_min = 1320 if user.final_call_minute is None else int(user.final_call_minute)
    return {
        "telegram_chat_id": int(user.telegram_chat_id),
        "cf_handle": user.cf_handle,
        "is_active": bool(user.is_active),
        "current_streak": int(user.current_streak),
        "longest_streak": int(user.longest_streak),
        "min_rating": int(user.min_rating),
        "daily_target": int(user.daily_target),
        "reminder_start_time": f"{start_min // 60:02d}:{start_min % 60:02d}",
        "reminder_start_minute": start_min,
        "reminder_interval_minutes": int(user.reminder_interval_minutes),
        "reminders_enabled": bool(user.reminders_enabled),
        "final_call_time": f"{final_min // 60:02d}:{final_min % 60:02d}",
        "final_call_minute": final_min,
        "final_call_enabled": bool(user.final_call_enabled),
        "buddy_chat_id": int(user.buddy_chat_id) if user.buddy_chat_id is not None else None,
        "count_repeats": bool(user.count_repeats),
        "count_attempts": bool(user.count_attempts),
        "contest_alerts_enabled": bool(user.contest_alerts_enabled),
        "contest_divs": user.contest_divs,
        "contest_alert_day": bool(user.contest_alert_day),
        "contest_alert_hour": bool(user.contest_alert_hour),
        "recommend_min": int(user.recommend_min) if user.recommend_min is not None else None,
        "recommend_max": int(user.recommend_max) if user.recommend_max is not None else None,
        "created_at": _format_ist_iso(user.created_at),
        "today_status": today_log.status if today_log is not None else "PENDING",
        "today_solved": int(today_log.problems_solved_count) if today_log is not None else 0,
        "last_solved_at": _format_ist_iso(last_solved_at),
        "total_solved": int(total_solved),
    }


def _load_user_detail(db: Session, chat_id: int) -> dict[str, Any] | None:
    user = db.get(User, chat_id)
    if user is None:
        return None
    today = today_ist()
    today_log = db.scalar(
        select(DailyLog).where(
            DailyLog.telegram_chat_id == chat_id,
            DailyLog.log_date == today,
        )
    )
    last_solved_at, total_solved = db.execute(
        select(func.max(SolvedProblem.solved_at), func.count(SolvedProblem.id)).where(
            SolvedProblem.telegram_chat_id == chat_id
        )
    ).one()
    return _serialize_user_detail(
        user,
        today_log=today_log,
        last_solved_at=last_solved_at,
        total_solved=total_solved or 0,
    )


def _list_users_sync(search: str | None) -> list[dict[str, Any]]:
    today = today_ist()

    def _query() -> list[dict[str, Any]]:
        with SessionLocal() as db:
            last_solve_subq = (
                select(
                    SolvedProblem.telegram_chat_id.label("chat_id"),
                    func.max(SolvedProblem.solved_at).label("last_solved_at"),
                )
                .group_by(SolvedProblem.telegram_chat_id)
                .subquery()
            )
            stmt = (
                select(User, DailyLog, last_solve_subq.c.last_solved_at)
                .outerjoin(
                    DailyLog,
                    (DailyLog.telegram_chat_id == User.telegram_chat_id)
                    & (DailyLog.log_date == today),
                )
                .outerjoin(
                    last_solve_subq,
                    last_solve_subq.c.chat_id == User.telegram_chat_id,
                )
                .order_by(User.telegram_chat_id)
            )
            cleaned_search = (search or "").strip()
            if cleaned_search:
                pattern = f"%{_escape_like(cleaned_search)}%"
                stmt = stmt.where(User.cf_handle.ilike(pattern, escape="\\"))

            results: list[dict[str, Any]] = []
            for user, today_log, last_solved_at in db.execute(stmt).all():
                results.append(
                    {
                        "telegram_chat_id": int(user.telegram_chat_id),
                        "cf_handle": user.cf_handle,
                        "is_active": bool(user.is_active),
                        "current_streak": int(user.current_streak),
                        "longest_streak": int(user.longest_streak),
                        "daily_target": int(user.daily_target),
                        "today_status": today_log.status if today_log is not None else "PENDING",
                        "today_solved": (
                            int(today_log.problems_solved_count) if today_log is not None else 0
                        ),
                        "last_solved_at": _format_ist_iso(last_solved_at),
                    }
                )
            return results

    return run_with_db_retry(_query, operation="admin list users")


def _get_user_sync(chat_id: int) -> dict[str, Any] | None:
    def _query() -> dict[str, Any] | None:
        with SessionLocal() as db:
            return _load_user_detail(db, chat_id)

    return run_with_db_retry(_query, operation="admin get user")


def _validate_and_apply_patch(
    user: User, payload: dict[str, Any]
) -> tuple[bool, str]:
    """Validate every field in payload before mutating user; return (ok, error_message)."""
    if not payload:
        return False, "No fields provided to update."

    unknown = sorted(set(payload.keys()) - _ALLOWED_PATCH_FIELDS)
    if unknown:
        return False, f"Unknown field(s): {', '.join(unknown)}."

    updates: dict[str, Any] = {}

    if "min_rating" in payload:
        val = payload["min_rating"]
        if not _is_strict_int(val):
            return False, "min_rating must be an integer."
        if val != 0 and (val < MIN_RATING_MIN or val > MIN_RATING_MAX):
            return (
                False,
                f"min_rating must be 0 (no minimum) or between {MIN_RATING_MIN} and {MIN_RATING_MAX}.",
            )
        updates["min_rating"] = int(val)

    if "daily_target" in payload:
        val = payload["daily_target"]
        if not _is_strict_int(val) or val < DAILY_TARGET_MIN or val > DAILY_TARGET_MAX:
            return (
                False,
                f"daily_target must be an integer between {DAILY_TARGET_MIN} and {DAILY_TARGET_MAX}.",
            )
        updates["daily_target"] = int(val)

    if "reminder_interval_minutes" in payload:
        val = payload["reminder_interval_minutes"]
        if not _is_strict_int(val) or val not in ALLOWED_INTERVALS:
            allowed = ", ".join(str(x) for x in ALLOWED_INTERVALS)
            return False, f"reminder_interval_minutes must be one of: {allowed}."
        updates["reminder_interval_minutes"] = int(val)

    eff_start = 1080 if user.reminder_start_minute is None else int(user.reminder_start_minute)
    eff_final = 1320 if user.final_call_minute is None else int(user.final_call_minute)

    if "reminder_start_time" in payload:
        parsed_start, err = _parse_hhmm(payload["reminder_start_time"], "reminder_start_time")
        if err is not None or parsed_start is None:
            return False, err or "Invalid reminder_start_time."
        if parsed_start < REMINDER_START_MIN or parsed_start > REMINDER_START_MAX:
            return (
                False,
                f"reminder_start_time must be between {format_minute(REMINDER_START_MIN)} "
                f"and {format_minute(REMINDER_START_MAX)}.",
            )
        if parsed_start % STEP_MINUTES != 0:
            return False, "reminder_start_time must be on a 30-minute boundary (e.g. 18:00 or 18:30)."
        eff_start = parsed_start
        updates["reminder_start_minute"] = parsed_start
        updates["reminder_start_time"] = f"{parsed_start // 60:02d}:{parsed_start % 60:02d}"

    if "final_call_time" in payload:
        parsed_final, err = _parse_hhmm(payload["final_call_time"], "final_call_time")
        if err is not None or parsed_final is None:
            return False, err or "Invalid final_call_time."
        if parsed_final < FINAL_CALL_MIN or parsed_final > FINAL_CALL_MAX:
            return (
                False,
                f"final_call_time must be between {format_minute(FINAL_CALL_MIN)} "
                f"and {format_minute(FINAL_CALL_MAX)}.",
            )
        if parsed_final % STEP_MINUTES != 0:
            return False, "final_call_time must be on a 30-minute boundary (e.g. 22:00 or 22:30)."
        eff_final = parsed_final
        updates["final_call_minute"] = parsed_final
        updates["final_call_time"] = f"{parsed_final // 60:02d}:{parsed_final % 60:02d}"

    if ("reminder_start_time" in payload or "final_call_time" in payload) and (
        eff_start > eff_final - STEP_MINUTES
    ):
        return (
            False,
            "reminder_start_time must be at least 30 minutes before final_call_time.",
        )

    if "buddy_chat_id" in payload:
        val = payload["buddy_chat_id"]
        if val is None or val == "":
            updates["buddy_chat_id"] = None
        else:
            if not _is_strict_int(val) or val == 0:
                return False, "buddy_chat_id must be a non-zero integer or null."
            if val == int(user.telegram_chat_id):
                return False, "buddy_chat_id cannot match the user's own telegram_chat_id."
            updates["buddy_chat_id"] = int(val)

    for bool_field in ("count_repeats", "count_attempts", "is_active"):
        if bool_field in payload:
            val = payload[bool_field]
            if not isinstance(val, bool):
                return False, f"{bool_field} must be true or false."
            updates[bool_field] = val

    if "current_streak" in payload:
        val = payload["current_streak"]
        if not _is_strict_int(val) or val < 0 or val > MAX_STREAK_VALUE:
            return False, f"current_streak must be a whole number between 0 and {MAX_STREAK_VALUE}."
        updates["current_streak"] = int(val)

    if "longest_streak" in payload:
        val = payload["longest_streak"]
        if not _is_strict_int(val) or val < 0 or val > MAX_STREAK_VALUE:
            return False, f"longest_streak must be a whole number between 0 and {MAX_STREAK_VALUE}."
        updates["longest_streak"] = int(val)

    for field, value in updates.items():
        setattr(user, field, value)

    eff_current = 0 if user.current_streak is None else max(0, int(user.current_streak))
    eff_longest = 0 if user.longest_streak is None else max(0, int(user.longest_streak))
    user.current_streak = eff_current
    user.longest_streak = max(eff_current, eff_longest)
    return True, ""


def _patch_user_sync(chat_id: int, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None:
            return 404, {"error": "User not found."}
        ok, err = _validate_and_apply_patch(user, payload)
        if not ok:
            return 400, {"error": err}

        # Keep today's daily_log consistent when admin edits streak fields.
        if "current_streak" in payload:
            today = today_ist()
            today_log = db.scalar(
                select(DailyLog).where(
                    DailyLog.telegram_chat_id == chat_id,
                    DailyLog.log_date == today,
                )
            )
            if today_log is not None:
                if not today_log.status:
                    today_log.status = "PENDING"
                if today_log.problems_solved_count is None or today_log.problems_solved_count < 0:
                    today_log.problems_solved_count = 0
                if user.current_streak == 0 and today_log.status == "COMPLETED":
                    today_log.status = "PENDING"
                    today_log.completion_notified = False

        db.commit()
        detail = _load_user_detail(db, chat_id)
        return 200, detail or {}


def _create_user_sync(telegram_chat_id: Any, cf_handle: Any) -> tuple[int, dict[str, Any]]:
    if not _is_strict_int(telegram_chat_id) or telegram_chat_id <= 0:
        return 400, {"error": "telegram_chat_id must be a positive integer."}
    if not isinstance(cf_handle, str):
        return 400, {"error": "cf_handle must be a string."}
    cleaned_handle = cf_handle.strip()
    if not _HANDLE_RE.fullmatch(cleaned_handle):
        return (
            400,
            {"error": "cf_handle must be 1-24 characters (letters, digits, _, -, .)."},
        )

    with SessionLocal() as db:
        if db.get(User, telegram_chat_id) is not None:
            return 409, {"error": f"User with telegram_chat_id {telegram_chat_id} already exists."}
        dup_handle = db.scalar(
            select(User.telegram_chat_id).where(func.lower(User.cf_handle) == cleaned_handle.lower())
        )
        if dup_handle is not None:
            return 409, {"error": f"Handle '{cleaned_handle}' is already registered."}

        user = User(
            telegram_chat_id=int(telegram_chat_id),
            cf_handle=cleaned_handle,
            is_active=True,
        )
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return 409, {"error": "A user with that chat ID or handle already exists."}
        detail = _load_user_detail(db, int(telegram_chat_id))
        return 201, detail or {}


def _delete_user_sync(chat_id: int, confirm: Any) -> tuple[int, dict[str, Any]]:
    if not isinstance(confirm, str):
        return 400, {"error": "confirm must be a string matching the user's handle."}

    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None:
            return 404, {"error": "User not found."}
        if not user.cf_handle or confirm != user.cf_handle:
            return 400, {"error": "Confirmation handle does not match."}

        handle = user.cf_handle
        del_logs = (
            db.execute(delete(DailyLog).where(DailyLog.telegram_chat_id == chat_id)).rowcount or 0
        )
        del_solved = (
            db.execute(
                delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == chat_id)
            ).rowcount
            or 0
        )
        db.execute(delete(ContestAlert).where(ContestAlert.chat_id == chat_id))
        db.execute(delete(User).where(User.telegram_chat_id == chat_id))
        db.commit()
        return 200, {
            "deleted": True,
            "telegram_chat_id": chat_id,
            "cf_handle": handle,
            "daily_logs_deleted": del_logs,
            "solved_problems_deleted": del_solved,
        }


def _send_test_message_sync(chat_id: int) -> tuple[int, dict[str, Any]]:
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None:
            return 404, {"error": "User not found."}

        res = send_message(chat_id, "Test message from admin", parse_mode=None)
        if res == "ok":
            return 200, {"ok": True, "status": "ok", "message": "Test message sent."}
        if res == "forbidden":
            user.is_active = False
            db.commit()
            return 200, {
                "ok": False,
                "status": "forbidden",
                "is_active": False,
                "message": "Telegram returned 403 (user blocked the bot). User marked inactive.",
            }
        return 502, {
            "ok": False,
            "status": "error",
            "error": "Failed to send test message via Telegram.",
        }


@page_router.get("/admin", response_model=None)
def admin_page(request: Request) -> FileResponse | PlainTextResponse:
    """Serve login page if unauthenticated, or the admin panel if session cookie is valid."""
    creds = _get_admin_secrets()
    if creds is None:
        return PlainTextResponse("Admin panel is not configured.", status_code=503)
    _, session_secret = creds
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if _verify_session_token(token, session_secret):
        return FileResponse(ADMIN_STATIC_DIR / "index.html", media_type="text/html")
    return FileResponse(ADMIN_STATIC_DIR / "login.html", media_type="text/html")


@page_router.post("/admin/login")
async def admin_login(request: Request) -> JSONResponse:
    """Verify ADMIN_PASSWORD with rate limiting and issue signed 12h session cookie."""
    creds = _get_admin_secrets()
    if creds is None:
        return JSONResponse(status_code=503, content={"error": "Admin panel is not configured."})
    admin_password, session_secret = creds

    ip = _client_ip(request)
    if _is_login_rate_limited(ip):
        return JSONResponse(
            status_code=429,
            content={"error": "Too many failed login attempts. Try again in 15 minutes."},
        )

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})

    if not isinstance(body, dict) or not isinstance(body.get("password"), str):
        _record_login_failure(ip)
        return JSONResponse(status_code=401, content={"error": "Invalid password."})

    submitted = body["password"]
    if not hmac.compare_digest(submitted.encode("utf-8"), admin_password.encode("utf-8")):
        _record_login_failure(ip)
        return JSONResponse(status_code=401, content={"error": "Invalid password."})

    _clear_login_failures(ip)
    token = _sign_session(session_secret)
    resp = JSONResponse(status_code=200, content={"ok": True})
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )
    return resp


@page_router.post("/admin/logout")
def admin_logout() -> JSONResponse:
    """Clear the admin session cookie."""
    if _get_admin_secrets() is None:
        return JSONResponse(status_code=503, content={"error": "Admin panel is not configured."})
    resp = JSONResponse(status_code=200, content={"ok": True})
    resp.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=True,
        samesite="strict",
    )
    return resp


def _get_status_sync() -> dict[str, Any]:
    def _query() -> dict[str, Any]:
        with SessionLocal() as db:
            return get_system_status(db)

    return run_with_db_retry(_query, operation="admin get system status")


@api_router.get("/status")
async def admin_get_status() -> JSONResponse:
    """Return read-only operational status (last tick, CF failures, last alert)."""
    data = await asyncio.to_thread(_get_status_sync)
    return JSONResponse(content=data)


@api_router.get("/users")
async def admin_list_users(search: str | None = Query(default=None, max_length=64)) -> JSONResponse:
    """List all users with summary fields, optionally filtered by handle substring."""
    users = await asyncio.to_thread(_list_users_sync, search)
    return JSONResponse(content={"users": users})


@api_router.get("/users/{chat_id}")
async def admin_get_user(chat_id: int) -> JSONResponse:
    """Fetch full details and settings for one user."""
    detail = await asyncio.to_thread(_get_user_sync, chat_id)
    if detail is None:
        return JSONResponse(status_code=404, content={"error": "User not found."})
    return JSONResponse(content=detail)


@api_router.patch("/users/{chat_id}")
async def admin_patch_user(chat_id: int, request: Request) -> JSONResponse:
    """Validate and update editable settings for one user."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"error": "Request body must be a JSON object."})

    status_code, content = await asyncio.to_thread(_patch_user_sync, chat_id, payload)
    return JSONResponse(status_code=status_code, content=content)


@api_router.post("/users")
async def admin_create_user(request: Request) -> JSONResponse:
    """Manually create a user with telegram_chat_id and cf_handle (rejecting duplicates)."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"error": "Request body must be a JSON object."})

    status_code, content = await asyncio.to_thread(
        _create_user_sync,
        payload.get("telegram_chat_id"),
        payload.get("cf_handle"),
    )
    return JSONResponse(status_code=status_code, content=content)


@api_router.delete("/users/{chat_id}")
async def admin_delete_user(chat_id: int, request: Request) -> JSONResponse:
    """Delete a user and their related logs/solves/alerts after exact handle confirmation."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})
    if not isinstance(payload, dict):
        return JSONResponse(status_code=400, content={"error": "Request body must be a JSON object."})

    status_code, content = await asyncio.to_thread(
        _delete_user_sync,
        chat_id,
        payload.get("confirm"),
    )
    return JSONResponse(status_code=status_code, content=content)


@api_router.post("/users/{chat_id}/test-message")
async def admin_send_test_message(chat_id: int) -> JSONResponse:
    """Send 'Test message from admin' via Telegram Bot API, deactivating on 403."""
    status_code, content = await asyncio.to_thread(_send_test_message_sync, chat_id)
    return JSONResponse(status_code=status_code, content=content)
