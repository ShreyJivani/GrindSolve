"""Self-check admin Telegram alerts, 1-hour cooldowns, and operational system_state."""

from datetime import datetime, timedelta, timezone
import logging
import threading
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

import app.config as app_config
from app.database import SessionLocal
from app.models import DailyLog, SystemState, User
from app.timeutils import IST, now_ist as current_now_ist, today_ist

logger = logging.getLogger(__name__)

ALERT_COOLDOWN_SECONDS = 3600.0
CF_FAILURE_THRESHOLD = 3
TG_FAILURE_THRESHOLD = 3
CF_CIRCUIT_BREAKER_MINUTES = 8
CF_BLOCK_BACKOFF_MINUTES: tuple[int, ...] = (10, 20, 40, 60)
CF_UNREACHABLE_REMINDER_MINUTES = 30

KEY_LAST_SUCCESS_TICK = "last_successful_tick_at"
KEY_CF_FAILURES = "consecutive_cf_failures"
KEY_TG_FAILURES = "consecutive_tg_failures"
KEY_CF_CIRCUIT_UNTIL = "cf_circuit_open_until"
KEY_CF_CIRCUIT_KIND = "cf_circuit_kind"
KEY_CF_BLOCK_LEVEL = "cf_block_level"
KEY_CF_UNREACHABLE_SINCE = "cf_unreachable_since"
KEY_CF_LAST_SUCCESS_AT = "cf_last_success_at"
KEY_LAST_ALERT_TYPE = "last_alert_type"
KEY_LAST_ALERT_AT = "last_alert_at"
KEY_LAST_ALERT_SUMMARY = "last_alert_summary"
KEY_ACTIVE_ALERTS = "active_alert_types"
_ALERT_SENT_PREFIX = "alert_sent:"

_mem_lock = threading.Lock()
_mem_last_sent: dict[str, float] = {}
_mem_active_alerts: set[str] = set()
_mem_tg_failures = 0


def _to_ist(dt: datetime | None) -> datetime:
    if dt is None:
        return current_now_ist()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _format_alert_time(dt: datetime) -> str:
    """Format IST datetime concisely as e.g. '6:45 PM IST'."""
    ist_dt = _to_ist(dt)
    hour24 = ist_dt.hour
    period = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12 or 12
    return f"{hour12}:{ist_dt.minute:02d} {period} IST"


def _format_status_datetime(iso_str: str | None) -> str:
    """Format stored ISO timestamp as e.g. '20 Dec, 6:45 PM IST' or 'Never'."""
    if not iso_str:
        return "Never"
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        return iso_str
    ist_dt = _to_ist(dt)
    return f"{ist_dt.day} {ist_dt.strftime('%b')}, {_format_alert_time(ist_dt)}"


def _parse_iso(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        return None
    return _to_ist(dt)


def _parse_int(raw: str | None, default: int = 0) -> int:
    if raw is None:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def get_admin_chat_id() -> int | None:
    """Return configured ADMIN_CHAT_ID if valid, else None (alerts silently disabled)."""
    raw = getattr(app_config, "ADMIN_CHAT_ID", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw != 0:
        return raw
    return None


def _get_state(db: Session, key: str) -> str | None:
    return db.scalar(select(SystemState.value).where(SystemState.key == key))


def _set_state(db: Session, key: str, value: str, *, commit: bool = False) -> None:
    now_utc = datetime.now(timezone.utc)
    stmt = (
        pg_insert(SystemState)
        .values(key=key, value=str(value), updated_at=now_utc)
        .on_conflict_do_update(
            index_elements=[SystemState.key],
            set_={"value": str(value), "updated_at": now_utc},
        )
    )
    db.execute(stmt)
    if commit:
        db.commit()


def _parse_active_alerts(raw: str | None) -> set[str]:
    if not raw:
        return set()
    return {item.strip() for item in raw.split(",") if item.strip()}


def _is_on_cooldown(
    alert_type: str,
    current_ist: datetime,
    *,
    db: Session | None,
    use_db_cooldown: bool,
) -> bool:
    """Return True if the same alert type was already sent within the past hour."""
    now_ts = current_ist.timestamp()
    if use_db_cooldown:
        try:
            if db is not None:
                last_iso = _get_state(db, f"{_ALERT_SENT_PREFIX}{alert_type}")
            else:
                with SessionLocal() as tmp_db:
                    last_iso = _get_state(tmp_db, f"{_ALERT_SENT_PREFIX}{alert_type}")
            last_dt = _parse_iso(last_iso)
            if last_dt is not None and (now_ts - last_dt.timestamp()) < ALERT_COOLDOWN_SECONDS:
                return True
        except Exception:
            logger.debug("Falling back to in-memory cooldown for alert_type=%s", alert_type)

    with _mem_lock:
        last_mem = _mem_last_sent.get(alert_type)
        if last_mem is not None and (now_ts - last_mem) < ALERT_COOLDOWN_SECONDS:
            return True
    return False


def _record_alert_sent(
    alert_type: str,
    summary: str,
    current_ist: datetime,
    *,
    db: Session | None,
    mark_active: bool,
    use_db_cooldown: bool,
) -> None:
    """Persist cooldown + last alert metadata in system_state (with in-memory fallback)."""
    now_ts = current_ist.timestamp()
    iso = current_ist.isoformat()
    with _mem_lock:
        _mem_last_sent[alert_type] = now_ts
        if mark_active and alert_type != "recovered":
            _mem_active_alerts.add(alert_type)

    if not use_db_cooldown:
        return

    def _write(session: Session) -> None:
        _set_state(session, f"{_ALERT_SENT_PREFIX}{alert_type}", iso)
        _set_state(session, KEY_LAST_ALERT_TYPE, alert_type)
        _set_state(session, KEY_LAST_ALERT_AT, iso)
        _set_state(session, KEY_LAST_ALERT_SUMMARY, summary[:240])
        if mark_active and alert_type != "recovered":
            active = _parse_active_alerts(_get_state(session, KEY_ACTIVE_ALERTS))
            active.add(alert_type)
            _set_state(session, KEY_ACTIVE_ALERTS, ",".join(sorted(active)))
        session.commit()

    try:
        if db is not None:
            _write(db)
        else:
            with SessionLocal() as tmp_db:
                _write(tmp_db)
    except Exception:
        logger.warning("Failed persisting alert state for alert_type=%s", alert_type)


def _clear_active_alerts(
    alert_types: set[str],
    *,
    db: Session | None,
) -> set[str]:
    """Remove recovered alert types from DB & memory, returning those that were actually active."""
    cleared: set[str] = set()
    with _mem_lock:
        cleared |= (_mem_active_alerts & alert_types)
        _mem_active_alerts.difference_update(alert_types)

    try:
        if db is not None:
            active = _parse_active_alerts(_get_state(db, KEY_ACTIVE_ALERTS))
            matched = active & alert_types
            if matched:
                cleared |= matched
                active.difference_update(alert_types)
                _set_state(db, KEY_ACTIVE_ALERTS, ",".join(sorted(active)), commit=True)
        else:
            with SessionLocal() as tmp_db:
                active = _parse_active_alerts(_get_state(tmp_db, KEY_ACTIVE_ALERTS))
                matched = active & alert_types
                if matched:
                    cleared |= matched
                    active.difference_update(alert_types)
                    _set_state(tmp_db, KEY_ACTIVE_ALERTS, ",".join(sorted(active)), commit=True)
    except Exception:
        logger.debug("Failed clearing active alerts in system_state")
    return cleared


def send_admin_alert(
    alert_type: str,
    message: str,
    *,
    db: Session | None = None,
    now_ist: datetime | None = None,
    force: bool = False,
    mark_active: bool = True,
    use_db_cooldown: bool = True,
) -> bool:
    """Send a short plain-English alert to ADMIN_CHAT_ID honoring 1-hour per-type cooldown.

    Never raises. Returns True only if a Telegram message was actually delivered.
    """
    admin_chat_id = get_admin_chat_id()
    if admin_chat_id is None:
        return False

    current_ist = _to_ist(now_ist)
    if not force and _is_on_cooldown(
        alert_type, current_ist, db=db, use_db_cooldown=use_db_cooldown
    ):
        return False

    time_str = _format_alert_time(current_ist)
    if alert_type == "recovered":
        text = f"✅ GrindSolve back to normal ({time_str}): {message}"
    else:
        text = f"⚠️ GrindSolve alert ({time_str}): {message}"

    try:
        from app.telegram_send import send_message

        res = send_message(
            admin_chat_id,
            text,
            parse_mode=None,
            track_admin_alert=False,
        )
    except Exception as exc:
        logger.warning("Admin alert send error for type=%s (%s)", alert_type, type(exc).__name__)
        return False

    if res != "ok":
        logger.warning("Admin alert send returned %s for type=%s", res, alert_type)
        return False

    _record_alert_sent(
        alert_type,
        message,
        current_ist,
        db=db,
        mark_active=mark_active,
        use_db_cooldown=use_db_cooldown,
    )
    return True


def _format_hhmm_ist(iso_str: str | None) -> str | None:
    """Format stored ISO timestamp as 24-hour 'HH:MM IST', or None if missing/invalid."""
    dt = _parse_iso(iso_str)
    if dt is None:
        return None
    return f"{dt.hour:02d}:{dt.minute:02d} IST"


def _set_unreachable_since_if_empty(db: Session, current_ist: datetime) -> None:
    existing = _parse_iso(_get_state(db, KEY_CF_UNREACHABLE_SINCE))
    if existing is None:
        _set_state(db, KEY_CF_UNREACHABLE_SINCE, current_ist.isoformat())


def open_cf_circuit_breaker(
    db: Session,
    now_ist: datetime | None = None,
    minutes: int = CF_CIRCUIT_BREAKER_MINUTES,
    *,
    kind: str = "rate_limit",
) -> datetime:
    """Open the Codeforces circuit breaker for `minutes` (default 8 for 429) in system_state."""
    current_ist = _to_ist(now_ist)
    open_until = current_ist + timedelta(minutes=max(1, int(minutes)))
    try:
        _set_state(db, KEY_CF_CIRCUIT_UNTIL, open_until.isoformat())
        _set_state(db, KEY_CF_CIRCUIT_KIND, kind)
        _set_unreachable_since_if_empty(db, current_ist)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("Failed persisting cf_circuit_open_until in system_state")
    return open_until


def open_cf_block_breaker(
    db: Session,
    now_ist: datetime | None = None,
) -> tuple[datetime, int, int]:
    """Open an escalating circuit breaker for CF blocks (10m -> 20m -> 40m -> 60m cap).

    Returns (open_until, new_level, pause_minutes).
    """
    current_ist = _to_ist(now_ist)
    level = 1
    pause_minutes = CF_BLOCK_BACKOFF_MINUTES[0]
    open_until = current_ist + timedelta(minutes=pause_minutes)
    try:
        prev_level = _parse_int(_get_state(db, KEY_CF_BLOCK_LEVEL), 0)
        level = prev_level + 1
        idx = min(level - 1, len(CF_BLOCK_BACKOFF_MINUTES) - 1)
        pause_minutes = CF_BLOCK_BACKOFF_MINUTES[idx]
        open_until = current_ist + timedelta(minutes=pause_minutes)
        _set_state(db, KEY_CF_BLOCK_LEVEL, str(level))
        _set_state(db, KEY_CF_CIRCUIT_UNTIL, open_until.isoformat())
        _set_state(db, KEY_CF_CIRCUIT_KIND, "block")
        _set_unreachable_since_if_empty(db, current_ist)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("Failed persisting escalating CF block breaker in system_state")
    return open_until, level, pause_minutes


def get_cf_circuit_info(
    db: Session,
    now_ist: datetime | None = None,
) -> dict[str, Any]:
    """Return open_until datetime (if currently open), kind, block level, and unreachable_since."""
    current_ist = _to_ist(now_ist)
    try:
        rows = db.execute(
            select(SystemState.key, SystemState.value).where(
                SystemState.key.in_(
                    [
                        KEY_CF_CIRCUIT_UNTIL,
                        KEY_CF_CIRCUIT_KIND,
                        KEY_CF_BLOCK_LEVEL,
                        KEY_CF_UNREACHABLE_SINCE,
                        KEY_CF_LAST_SUCCESS_AT,
                    ]
                )
            )
        ).all()
        state = {k: v for k, v in rows}
    except Exception:
        return {
            "open_until": None,
            "kind": None,
            "block_level": 0,
            "unreachable_since": None,
            "last_success_at": None,
        }
    until_dt = _parse_iso(state.get(KEY_CF_CIRCUIT_UNTIL) or None)
    is_open = until_dt is not None and current_ist < until_dt
    return {
        "open_until": until_dt if is_open else None,
        "kind": (state.get(KEY_CF_CIRCUIT_KIND) or None) if is_open else None,
        "block_level": _parse_int(state.get(KEY_CF_BLOCK_LEVEL), 0),
        "unreachable_since": _parse_iso(state.get(KEY_CF_UNREACHABLE_SINCE) or None),
        "last_success_at": _parse_iso(state.get(KEY_CF_LAST_SUCCESS_AT) or None),
    }


def get_cf_circuit_open_until(
    db: Session,
    now_ist: datetime | None = None,
) -> datetime | None:
    """Return expiry datetime if the CF circuit breaker is currently open, else None."""
    return get_cf_circuit_info(db, now_ist)["open_until"]


def is_cf_unreachable_30m(
    db: Session,
    now_ist: datetime | None = None,
    minutes: int = CF_UNREACHABLE_REMINDER_MINUTES,
) -> bool:
    """Return True when Codeforces has not answered successfully for >= 30 min during an outage."""
    current_ist = _to_ist(now_ist)
    threshold = timedelta(minutes=max(1, int(minutes)))
    try:
        rows = db.execute(
            select(SystemState.key, SystemState.value).where(
                SystemState.key.in_(
                    [
                        KEY_CF_CIRCUIT_UNTIL,
                        KEY_CF_UNREACHABLE_SINCE,
                        KEY_CF_LAST_SUCCESS_AT,
                        KEY_CF_FAILURES,
                    ]
                )
            )
        ).all()
        state = {k: v for k, v in rows}
    except Exception:
        return False

    until_dt = _parse_iso(state.get(KEY_CF_CIRCUIT_UNTIL) or None)
    circuit_open = until_dt is not None and current_ist < until_dt
    unreach_dt = _parse_iso(state.get(KEY_CF_UNREACHABLE_SINCE) or None)
    last_ok_dt = _parse_iso(state.get(KEY_CF_LAST_SUCCESS_AT) or None)
    cf_fails = _parse_int(state.get(KEY_CF_FAILURES), 0)

    if unreach_dt is not None and (current_ist - unreach_dt) >= threshold:
        return True
    if last_ok_dt is not None and (current_ist - last_ok_dt) >= threshold:
        if circuit_open or unreach_dt is not None or cf_fails > 0:
            return True
    return False


def clear_cf_circuit_breaker(db: Session) -> None:
    """Clear an expired/recovered Codeforces circuit breaker entry."""
    try:
        _set_state(db, KEY_CF_CIRCUIT_UNTIL, "")
        _set_state(db, KEY_CF_CIRCUIT_KIND, "")
        _set_state(db, KEY_CF_BLOCK_LEVEL, "0")
        _set_state(db, KEY_CF_UNREACHABLE_SINCE, "")
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def record_cf_success(db: Session, now_ist: datetime | None = None) -> None:
    """Record a real successful Codeforces answer and reset block/breaker state."""
    current_ist = _to_ist(now_ist)
    try:
        _set_state(db, KEY_CF_LAST_SUCCESS_AT, current_ist.isoformat())
        _set_state(db, KEY_CF_CIRCUIT_UNTIL, "")
        _set_state(db, KEY_CF_CIRCUIT_KIND, "")
        _set_state(db, KEY_CF_BLOCK_LEVEL, "0")
        _set_state(db, KEY_CF_UNREACHABLE_SINCE, "")
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("Failed recording CF success state in system_state")


def record_tick_success(db: Session, now_ist: datetime | None = None) -> bool:
    """Record last successful tick, reset CF failure counter, and send recovery alert if needed.

    Does NOT clear CF block level or unreachable_since (only a real CF answer does that).
    """
    current_ist = _to_ist(now_ist)
    try:
        _set_state(db, KEY_LAST_SUCCESS_TICK, current_ist.isoformat())
        _set_state(db, KEY_CF_FAILURES, "0")
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("Failed recording successful tick timestamp in system_state")

    cleared = _clear_active_alerts({"cf_failures", "tick_error", "db_down"}, db=db)
    if cleared:
        return send_admin_alert(
            "recovered",
            "Ticks and Codeforces checks are working normally again.",
            db=db,
            now_ist=current_ist,
            force=True,
            mark_active=False,
        )
    return False


def record_cf_failure(
    db: Session,
    reason: str = "rate limit",
    now_ist: datetime | None = None,
) -> tuple[int, bool]:
    """Increment consecutive CF failure count; alert admin at >= 3 ticks in a row."""
    current_ist = _to_ist(now_ist)
    count = 1
    try:
        count = _parse_int(_get_state(db, KEY_CF_FAILURES), 0) + 1
        _set_state(db, KEY_CF_FAILURES, str(count), commit=True)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.warning("Failed updating consecutive_cf_failures in system_state")
        return count, False

    if count >= CF_FAILURE_THRESHOLD:
        sent = send_admin_alert(
            "cf_failures",
            f"Codeforces has failed {count} ticks in a row ({reason}). No streaks were affected.",
            db=db,
            now_ist=current_ist,
        )
        return count, sent
    return count, False


def record_tg_send_result(
    res: str,
    *,
    now_ist: datetime | None = None,
) -> bool:
    """Track consecutive non-403 Telegram send failures; alert admin at 3 in a row.

    Zero DB queries on normal healthy 'ok' sends.
    """
    global _mem_tg_failures
    if res == "forbidden":
        return False

    if res == "ok":
        with _mem_lock:
            had_failures = _mem_tg_failures > 0 or "tg_failures" in _mem_active_alerts
            _mem_tg_failures = 0
        if not had_failures:
            return False
        try:
            with SessionLocal() as db:
                _set_state(db, KEY_TG_FAILURES, "0", commit=True)
                cleared = _clear_active_alerts({"tg_failures"}, db=db)
        except Exception:
            cleared = _clear_active_alerts({"tg_failures"}, db=None)
        if cleared:
            return send_admin_alert(
                "recovered",
                "Telegram message delivery is working normally again.",
                now_ist=now_ist,
                force=True,
                mark_active=False,
            )
        return False

    # Non-403 error
    with _mem_lock:
        _mem_tg_failures += 1
        count = _mem_tg_failures

    try:
        with SessionLocal() as db:
            db_count = _parse_int(_get_state(db, KEY_TG_FAILURES), 0) + 1
            count = max(count, db_count)
            _set_state(db, KEY_TG_FAILURES, str(count), commit=True)
    except Exception:
        pass

    if count >= TG_FAILURE_THRESHOLD:
        return send_admin_alert(
            "tg_failures",
            f"Telegram sending has failed {count} times in a row (not 403).",
            now_ist=now_ist,
        )
    return False


def get_system_status(db: Session, now_ist: datetime | None = None) -> dict[str, Any]:
    """Return read-only operational status for /admin and hidden /status command."""
    current_ist = _to_ist(now_ist)
    keys = [
        KEY_LAST_SUCCESS_TICK,
        KEY_CF_FAILURES,
        KEY_TG_FAILURES,
        KEY_CF_CIRCUIT_UNTIL,
        KEY_CF_CIRCUIT_KIND,
        KEY_CF_BLOCK_LEVEL,
        KEY_CF_UNREACHABLE_SINCE,
        KEY_CF_LAST_SUCCESS_AT,
        KEY_LAST_ALERT_TYPE,
        KEY_LAST_ALERT_AT,
        KEY_LAST_ALERT_SUMMARY,
    ]
    rows = db.execute(
        select(SystemState.key, SystemState.value).where(SystemState.key.in_(keys))
    ).all()
    state = {k: v for k, v in rows}

    active_users = (
        db.scalar(
            select(func.count(User.telegram_chat_id)).where(
                User.is_active.is_(True),
                User.cf_handle.is_not(None),
            )
        )
        or 0
    )

    today = current_ist.date() if now_ist is not None else today_ist()
    rollover_pending_count = (
        db.scalar(
            select(func.count(func.distinct(DailyLog.telegram_chat_id)))
            .join(User, User.telegram_chat_id == DailyLog.telegram_chat_id)
            .where(
                User.is_active.is_(True),
                User.cf_handle.is_not(None),
                DailyLog.log_date < today,
                DailyLog.status.notin_(["COMPLETED", "MISSED", "FROZEN"]),
            )
        )
        or 0
    )

    circuit_raw = state.get(KEY_CF_CIRCUIT_UNTIL) or None
    circuit_dt = _parse_iso(circuit_raw)
    circuit_open = circuit_dt is not None and current_ist < circuit_dt
    circuit_mins_left = (
        max(1, int((circuit_dt - current_ist).total_seconds() // 60) + 1)
        if circuit_open and circuit_dt is not None
        else 0
    )
    circuit_kind = (state.get(KEY_CF_CIRCUIT_KIND) or None) if circuit_open else None
    block_level = _parse_int(state.get(KEY_CF_BLOCK_LEVEL), 0)
    unreach_iso = state.get(KEY_CF_UNREACHABLE_SINCE) or None
    unreach_ist = _format_hhmm_ist(unreach_iso)
    last_cf_ok_iso = state.get(KEY_CF_LAST_SUCCESS_AT) or None

    last_tick_iso = state.get(KEY_LAST_SUCCESS_TICK) or None
    last_tick_dt = _parse_iso(last_tick_iso)
    mins_since = (
        max(0, int((current_ist - last_tick_dt).total_seconds() // 60))
        if last_tick_dt is not None
        else None
    )

    last_alert_type = state.get(KEY_LAST_ALERT_TYPE) or None
    last_alert_at = state.get(KEY_LAST_ALERT_AT) or None
    last_alert_summary = state.get(KEY_LAST_ALERT_SUMMARY) or None

    return {
        "last_successful_tick_at": last_tick_iso,
        "last_successful_tick_ist": _format_status_datetime(last_tick_iso),
        "minutes_since_last_tick": mins_since,
        "active_users": int(active_users),
        "consecutive_cf_failures": _parse_int(state.get(KEY_CF_FAILURES), 0),
        "consecutive_tg_failures": _parse_int(state.get(KEY_TG_FAILURES), 0),
        "cf_circuit_open": circuit_open,
        "cf_circuit_kind": circuit_kind,
        "cf_block_level": block_level,
        "cf_circuit_open_until": circuit_dt.isoformat() if circuit_open and circuit_dt else None,
        "cf_circuit_open_until_ist": _format_alert_time(circuit_dt) if circuit_open and circuit_dt else None,
        "cf_circuit_minutes_left": circuit_mins_left,
        "cf_unreachable_since": unreach_iso,
        "cf_unreachable_since_ist": unreach_ist,
        "cf_last_success_at": last_cf_ok_iso,
        "rollover_pending_count": int(rollover_pending_count),
        "last_alert_type": last_alert_type,
        "last_alert_at": last_alert_at,
        "last_alert_ist": _format_status_datetime(last_alert_at) if last_alert_at else "None",
        "last_alert_summary": last_alert_summary,
        "alerts_configured": get_admin_chat_id() is not None,
    }


def reset_in_memory_alert_state() -> None:
    """Reset in-memory fallback cooldown/counters (intended for tests only)."""
    global _mem_tg_failures
    with _mem_lock:
        _mem_last_sent.clear()
        _mem_active_alerts.clear()
        _mem_tg_failures = 0
