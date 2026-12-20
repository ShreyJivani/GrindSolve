"""Telegram bot command handlers and Application builder."""

import asyncio
from datetime import timedelta
import html
import logging
import re

import httpx
from sqlalchemy import delete, func, select
from telegram import InlineKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from app.admin_alerts import get_admin_chat_id, get_system_status
from app.cache import known_tags, recommend_problem
from app.callbacks import (
    _load_main_menu_for_user,
    _recommend_screen_for_user,
    handle_callback,
)
from app.codeforces import (
    CFRateLimited,
    CFUnavailable,
    classify_contest,
    fetch_upcoming_contests,
    fetch_user_info,
    verify_handle,
)
from app.completion import complete_day_and_notify
from app.config import PUBLIC_URL, settings
from app.contests import format_duration
from app.database import SessionLocal
from app.leaderboard import get_leaderboard
from app.messages import (
    completion_milestone_for_user,
    help_message,
    streak_message,
)
from app.models import DailyLog, ProblemCache, SolvedProblem, User
from app.onboarding import (
    MAX_HANDLE_TRIES,
    MODE_CREATE,
    MODE_SWITCH,
    MODE_UPDATE,
    OB_ANSWERS_KEY,
    OB_CANDIDATE_KEY,
    OB_MODE_KEY,
    OB_STATE_KEY,
    OB_TRIES_KEY,
    STATE_AWAIT_HANDLE,
    STATE_CONFIRM_HANDLE,
    clear_onboarding_state,
)
from app.poller import poll_user, seed_history
from app.streak_backfill import backfill_streak
from app.timeutils import now_ist as current_now_ist, today_ist
from app.ui import (
    BOTTOM_KEYBOARD,
    PERSISTENT_BUTTON_LABELS,
    build_admin_status_card,
    build_buddy_request_screen,
    build_contests_screen,
    build_error_screen,
    build_help_screen,
    build_leaderboard_markup,
    build_leaderboard_message,
    build_onboarding_ask_handle_screen,
    build_onboarding_confirm_screen,
    build_settings_home,
    build_streak_card_markup,
    build_unregistered_screen,
    build_welcome_new_screen,
    error_message,
)
from app.user_settings import (
    auto_min_rating_for_cf_rating,
    describe_interval,
    describe_recommend_range,
    format_contest_divs,
    format_minute,
    get_settings,
    parse_contest_divs,
    parse_range_text,
    set_buddy_chat_id,
    set_count_attempts,
    set_count_repeats,
    set_daily_target,
    set_min_rating,
    set_recommend_auto,
    set_recommend_range,
    verify_buddy_token,
)

logger = logging.getLogger(__name__)
# Suppress httpx/httpcore INFO logs so Telegram bot token URLs are never printed.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _handle_start_sync(chat_id: int) -> str:
    """Handle /start DB state and build the welcome reply."""
    text, _, _, _ = _handle_start_ui_sync(chat_id, args=[])
    return text


def _handle_start_ui_sync(
    chat_id: int, args: list[str]
) -> tuple[str, InlineKeyboardMarkup | None, bool, bool]:
    """Handle /start (including buddy deep-links) and return (text, markup, is_html, send_bottom_kb)."""
    if len(args) == 1 and args[0].startswith("buddy_"):
        inviter_chat_id = verify_buddy_token(args[0])
        if inviter_chat_id is None:
            return "❌ That buddy invite link is invalid or expired.", None, True, False
        if inviter_chat_id == chat_id:
            return (
                "ℹ️ You can't accept your own buddy invite. Send this link to a friend instead!",
                None,
                True,
                False,
            )
        with SessionLocal() as db:
            inviter = db.get(User, inviter_chat_id)
            if inviter is None or not inviter.is_active or not inviter.cf_handle:
                return "⚠️ That buddy invite is no longer valid.", None, True, False
            text, markup = build_buddy_request_screen(inviter.cf_handle, inviter_chat_id)
            return text, markup, True, False

    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is not None and user.cf_handle:
            user.is_active = True
            db.commit()
            menu_text, menu_markup = _load_main_menu_for_user(db, user)
            welcome = "👋 <b>Welcome back! Your GrindSolve streak tracker is active again.</b>\n\n"
            return welcome + menu_text, menu_markup, True, True

    text, markup = build_welcome_new_screen()
    return text, markup, True, False


def _handle_menu_sync(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Build the HTML main menu for a registered user or /register instructions."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return build_unregistered_screen()
        return _load_main_menu_for_user(db, user)


def _handle_settings_home_ui_sync(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Build the interactive Settings Home HTML screen or /register instructions."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return build_unregistered_screen()
        return build_settings_home(user, public_url=PUBLIC_URL)


def _handle_recommend_ui_sync(
    chat_id: int,
    tag: str | None,
    rating_range: tuple[int, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build interactive /recommend problem HTML screen or /register instructions."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return build_unregistered_screen()
        return _recommend_screen_for_user(db, user, tag=tag, rating_range=rating_range)


def _help_text() -> str:
    return help_message()


def _verify_onboarding_handle_sync(chat_id: int, handle: str) -> dict[str, object]:
    """Verify a handle via Codeforces user.info and check ownership without leaking others."""
    cleaned = handle.strip()
    if not cleaned:
        return {"outcome": "not_found", "handle": "", "rating": None, "min_rating": 800, "is_existing_user": False}

    with SessionLocal() as db:
        existing_user = db.get(User, chat_id)
        is_existing = existing_user is not None and bool(existing_user.cf_handle)
        if is_existing and existing_user.cf_handle and existing_user.cf_handle.lower() == cleaned.lower():
            return {
                "outcome": "already_mine",
                "handle": existing_user.cf_handle,
                "rating": None,
                "min_rating": int(existing_user.min_rating),
                "is_existing_user": True,
            }

    info = fetch_user_info(cleaned)
    status = info["status"]
    if status == "not_found":
        return {"outcome": "not_found", "handle": cleaned, "rating": None, "min_rating": 800, "is_existing_user": is_existing}
    if status != "valid":
        return {"outcome": "error", "handle": cleaned, "rating": None, "min_rating": 800, "is_existing_user": is_existing}

    canonical = str(info["handle"])
    rating = info["rating"]

    with SessionLocal() as db:
        existing_user = db.get(User, chat_id)
        is_existing = existing_user is not None and bool(existing_user.cf_handle)
        if is_existing and existing_user.cf_handle and existing_user.cf_handle.lower() == canonical.lower():
            return {
                "outcome": "already_mine",
                "handle": existing_user.cf_handle,
                "rating": rating,
                "min_rating": int(existing_user.min_rating),
                "is_existing_user": True,
            }
        other_owner = db.scalar(
            select(User.telegram_chat_id).where(
                func.lower(User.cf_handle) == canonical.lower(),
                User.telegram_chat_id != chat_id,
            )
        )
        if other_owner is not None:
            return {"outcome": "taken", "handle": canonical, "rating": rating, "min_rating": 800, "is_existing_user": is_existing}

    return {
        "outcome": "valid",
        "handle": canonical,
        "rating": rating,
        "min_rating": auto_min_rating_for_cf_rating(rating),
        "is_existing_user": is_existing,
    }


def _handle_register_ui_sync(chat_id: int, handle: str) -> tuple[str, bool]:
    """Validate handle with Codeforces, register/update user, seed solves; return (html, is_new_user)."""
    safe_handle = html.escape(handle)
    with SessionLocal() as db:
        existing_user = db.get(User, chat_id)
        was_unregistered = existing_user is None or not existing_user.cf_handle
        if (
            existing_user is not None
            and existing_user.cf_handle
            and existing_user.cf_handle.lower() == handle.lower()
        ):
            return (
                f"✅ You're already registered with handle <b>{html.escape(existing_user.cf_handle)}</b>.",
                False,
            )

        other_owner = db.scalar(
            select(User).where(
                func.lower(User.cf_handle) == handle.lower(),
                User.telegram_chat_id != chat_id,
            )
        )
        if other_owner is not None:
            return f"⚠️ Handle '{safe_handle}' is already linked to another chat.", False

    # Check Codeforces before touching the database.
    status = verify_handle(handle)
    if status == "not_found":
        return f"❌ Codeforces handle '{safe_handle}' does not exist.", False
    if status == "error":
        return "⚠️ Codeforces isn't responding right now. Please try again in a minute.", False

    with SessionLocal() as db:
        user = db.get(User, chat_id)
        was_unregistered = user is None or not user.cf_handle
        if user is None:
            user = User(
                telegram_chat_id=chat_id,
                cf_handle=handle,
                is_active=True,
            )
            db.add(user)
        else:
            if user.cf_handle != handle:
                db.execute(
                    delete(SolvedProblem).where(SolvedProblem.telegram_chat_id == chat_id)
                )
            user.cf_handle = handle
            user.is_active = True

        # Flush without committing so a seeding failure rolls back cleanly (no half-registered user).
        db.flush()

        if not seed_history(db, user):
            db.rollback()
            return (
                "⚠️ Couldn't load your Codeforces history right now. Please try /register again in a minute.",
                False,
            )

        loaded_count = (
            db.scalar(
                select(func.count())
                .select_from(SolvedProblem)
                .where(SolvedProblem.telegram_chat_id == chat_id)
            )
            or 0
        )
        backfill = backfill_streak(db, user)
        db.commit()
        return (
            f"✅ <b>Registered as {safe_handle}!</b>\n"
            f"Loaded {loaded_count} solved problems.\n"
            f"Your streak so far: <b>{backfill['current_streak']}</b> days 🔥",
            was_unregistered,
        )


def _handle_register_sync(chat_id: int, handle: str) -> str:
    """Validate handle with Codeforces, register/update user, and seed solve history."""
    text, _ = _handle_register_ui_sync(chat_id, handle)
    return text


def _handle_streak_with_milestone_sync(chat_id: int) -> tuple[str, str | None]:
    """Poll Codeforces live and build formatted streak HTML plus milestone text only at completion."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return build_unregistered_screen()[0], None

        try:
            poll_result = poll_user(db, user)
            cf_busy = False
        except (CFRateLimited, CFUnavailable):
            poll_result = "skipped"
            cf_busy = True
        db.refresh(user)

        now_ist = current_now_ist()
        today = now_ist.date()
        start_day = today - timedelta(days=6)
        monday = today - timedelta(days=today.weekday())
        fetch_start = min(start_day, monday)
        rows = db.execute(
            select(DailyLog.log_date, DailyLog.status, DailyLog.problems_solved_count).where(
                DailyLog.telegram_chat_id == chat_id,
                DailyLog.log_date >= fetch_start,
                DailyLog.log_date <= today,
            )
        ).all()
        by_day = {d: (st, cnt) for d, st, cnt in rows if d is not None}
        week_statuses = [
            by_day.get(start_day + timedelta(days=offset), (None, 0))[0]
            for offset in range(7)
        ]
        status_by_date = {d: st for d, (st, _) in by_day.items()}
        raw_today_status, raw_solved_today = by_day.get(today, ("PENDING", 0))
        today_status = raw_today_status or "PENDING"
        solved_today = 0 if raw_solved_today is None else max(0, int(raw_solved_today))
        cur_streak = 0 if user.current_streak is None else max(0, int(user.current_streak))
        best_streak = max(cur_streak, 0 if user.longest_streak is None else int(user.longest_streak))
        daily_target = 1 if (user.daily_target is None or int(user.daily_target) <= 0) else int(user.daily_target)

        if poll_result == "completed":
            today_log = db.scalar(
                select(DailyLog).where(
                    DailyLog.telegram_chat_id == chat_id,
                    DailyLog.log_date == today,
                )
            )
            if today_log is not None:
                complete_day_and_notify(db, user, today_log, send_milestone=False)

        warning = (
            "Codeforces is busy, try again in a minute."
            if cf_busy
            else (
                "Codeforces couldn't be checked right now; numbers may be slightly behind."
                if poll_result in ("skipped", "error")
                else None
            )
        )
        reply = streak_message(
            user.cf_handle,
            cur_streak,
            best_streak,
            solved_today,
            daily_target,
            today_status,
            week_statuses,
            now_ist,
            status_by_date=status_by_date,
            warning=warning,
        )
        milestone_text = (
            completion_milestone_for_user(cur_streak, user.cf_handle)
            if poll_result == "completed"
            else None
        )
        return reply, milestone_text


def _handle_streak_sync(chat_id: int) -> str:
    """Poll Codeforces live for this user and return formatted today's streak summary."""
    reply, _ = _handle_streak_with_milestone_sync(chat_id)
    return reply


def _format_settings(user: User) -> str:
    """Render the current user settings and usage instructions safely even on None fields."""
    raw_mr = 800 if user.min_rating is None else int(user.min_rating)
    raw_target = 1 if (user.daily_target is None or int(user.daily_target) <= 0) else int(user.daily_target)
    min_rating = "0 (no minimum)" if raw_mr == 0 else str(raw_mr)
    buddy = str(user.buddy_chat_id) if user.buddy_chat_id is not None else "not set"
    repeats = "on" if bool(user.count_repeats) else "off"
    attempts = "on" if bool(user.count_attempts) else "off"

    s = get_settings(user)
    rem_state = "on" if s["reminders_enabled"] else "off"
    rem_start = format_minute(s["reminder_start_minute"])
    rem_interval = describe_interval(s["reminder_interval_minutes"])
    fc_time = format_minute(s["final_call_minute"])
    fc_state = f"on ({fc_time} IST)" if s["final_call_enabled"] else f"off ({fc_time} IST)"

    ca_state = "on" if s["contest_alerts_enabled"] else "off"
    ca_divs = format_contest_divs(s["contest_divs"])
    timing_parts = []
    if s["contest_alert_day"]:
        timing_parts.append("1 day before")
    if s["contest_alert_hour"]:
        timing_parts.append("1 hour before")
    ca_timing = ", ".join(timing_parts) if timing_parts else "none"

    return (
        f"⚙️ Settings for {user.cf_handle or 'coder'}:\n"
        f"• Daily target: {raw_target}\n"
        f"• Minimum rating: {min_rating}\n"
        f"• Recommend range: {describe_recommend_range(user)}\n"
        f"• Buddy chat ID: {buddy}\n"
        f"• Count repeats: {repeats}\n"
        f"• Count attempts: {attempts}\n"
        f"• Reminders: {rem_state} ({rem_start} IST, {rem_interval})\n"
        f"• Final call: {fc_state}\n"
        f"• Contest alerts: {ca_state} ({ca_divs}; {ca_timing})\n\n"
        "Update with:\n"
        "/settings target <1-10>\n"
        "/settings minrating <0 or 800-3500>\n"
        "/settings recrange <min> <max> | auto\n"
        "/settings buddy <chat_id | off>\n"
        "/settings repeats <on | off>\n"
        "/settings attempts <on | off>"
    )


def _handle_settings_sync(chat_id: int, args: list[str]) -> str:
    """View or update per-user accountability settings."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return "ℹ️ You aren't registered yet. Use /register <handle> first."

        if not args:
            return _format_settings(user)

        subcmd = args[0].lower()

        if subcmd == "recrange":
            if len(args) == 2 and args[1].strip().lower() == "auto":
                ok, msg = set_recommend_auto(db, user)
                return f"✅ {msg}" if ok else f"❌ {msg}"
            if len(args) == 2:
                parsed = parse_range_text(args[1])
                if parsed is not None:
                    ok, msg = set_recommend_range(db, user, parsed[0], parsed[1])
                    return f"✅ {msg}" if ok else f"❌ {msg}"
                return (
                    "❌ Use '/settings recrange <min> <max>' "
                    "(multiples of 100 from 800 to 3500) or '/settings recrange auto'."
                )
            if len(args) == 3:
                try:
                    min_val = int(args[1].strip())
                    max_val = int(args[2].strip())
                except ValueError:
                    return "❌ Range bounds must be whole numbers (multiples of 100 from 800 to 3500)."
                ok, msg = set_recommend_range(db, user, min_val, max_val)
                return f"✅ {msg}" if ok else f"❌ {msg}"
            return (
                "❌ Use '/settings recrange <min> <max>' "
                "(multiples of 100 from 800 to 3500) or '/settings recrange auto'."
            )

        if len(args) != 2:
            return (
                "❌ Invalid command format.\n"
                "Use /settings to see all options and usage."
            )

        raw_val = args[1].strip()

        if subcmd == "target":
            try:
                val = int(raw_val)
            except ValueError:
                return "❌ Target must be a whole number from 1 to 10."
            ok, msg = set_daily_target(db, user, val)
            return f"✅ {msg}" if ok else f"❌ {msg}"

        if subcmd == "minrating":
            try:
                val = int(raw_val)
            except ValueError:
                return "❌ Minimum rating must be 0 or a number from 800 to 3500."
            ok, msg = set_min_rating(db, user, val)
            return f"✅ {msg}" if ok else f"❌ {msg}"

        if subcmd == "buddy":
            if raw_val.lower() == "off":
                ok, msg = set_buddy_chat_id(db, user, None)
                return f"✅ {msg}" if ok else f"❌ {msg}"
            try:
                val = int(raw_val)
            except ValueError:
                return "❌ Buddy must be a numeric chat ID or 'off'."
            ok, msg = set_buddy_chat_id(db, user, val)
            return f"✅ {msg}" if ok else f"❌ {msg}"

        if subcmd == "repeats":
            choice = raw_val.lower()
            if choice not in ("on", "off"):
                return "❌ Use '/settings repeats on' or '/settings repeats off'."
            ok, msg = set_count_repeats(db, user, choice == "on")
            return f"✅ Count repeats set to {choice}." if ok else f"❌ {msg}"

        if subcmd == "attempts":
            choice = raw_val.lower()
            if choice not in ("on", "off"):
                return "❌ Use '/settings attempts on' or '/settings attempts off'."
            ok, msg = set_count_attempts(db, user, choice == "on")
            return f"✅ Count attempts set to {choice}." if ok else f"❌ {msg}"

        return "❌ Unknown setting. Send /settings to see valid options."


_RECOMMEND_USAGE = (
    "Usage: /recommend [tag] [min-max]\n"
    "Examples: /recommend dp, /recommend 1200-1500, /recommend dp 1200-1500 "
    "(multiples of 100 from 800 to 3500, min <= max)."
)


def _looks_like_range_attempt(tokens: list[str]) -> bool:
    """Return True if tokens resemble a malformed or out-of-bounds rating range."""
    if not tokens:
        return False
    for tok in tokens:
        if re.fullmatch(r"\d+", tok):
            return True
        if re.fullmatch(r"\d+(?:-\d*)+", tok) or re.fullmatch(r"-\d+", tok):
            return True
    joined = " ".join(tokens)
    if re.search(r"\d+\s*-\s*\d+", joined):
        return True
    return False


def _parse_recommend_args(
    args: list[str] | None,
) -> tuple[str | None, tuple[int, int] | None, str | None]:
    """Parse optional tag and optional range in either order; return (tag, range, error_msg)."""
    tokens = [part.strip() for part in " ".join(args or []).split() if part.strip()]
    if not tokens:
        return None, None, None

    full_range = parse_range_text(" ".join(tokens))
    if full_range is not None:
        return None, full_range, None

    for k in (3, 2, 1):
        if len(tokens) > k:
            if k == 3 and tokens[1] != "-":
                pass
            else:
                pref_range = parse_range_text(" ".join(tokens[:k]))
                if pref_range is not None:
                    rest = tokens[k:]
                    if _looks_like_range_attempt(rest):
                        return None, None, _RECOMMEND_USAGE
                    return " ".join(rest), pref_range, None

            if k == 3 and tokens[-2] != "-":
                pass
            else:
                suf_range = parse_range_text(" ".join(tokens[-k:]))
                if suf_range is not None:
                    rest = tokens[:-k]
                    if _looks_like_range_attempt(rest):
                        return None, None, _RECOMMEND_USAGE
                    return " ".join(rest), suf_range, None

    if _looks_like_range_attempt(tokens):
        return None, None, _RECOMMEND_USAGE

    return " ".join(tokens), None, None


def _handle_recommend_sync(
    chat_id: int,
    tag: str | None,
    rating_range: tuple[int, int] | None = None,
) -> str:
    """Recommend one unsolved Codeforces problem matching user settings and optional tag/range."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return "ℹ️ You aren't registered yet. Use /register <handle> first."

        has_cache = db.scalar(select(ProblemCache.problem_key).limit(1)) is not None
        if not has_cache:
            return "⏳ The problem list is still being prepared. Please try again in about 10 minutes."

        cleaned_tag = tag.strip() if tag and tag.strip() else None
        if cleaned_tag is not None:
            all_tags = known_tags(db)
            if cleaned_tag.lower() not in {t.lower() for t in all_tags}:
                sample = ", ".join(all_tags[:15])
                if sample:
                    return f"❌ '{cleaned_tag}' isn't a known tag.\nExample tags: {sample}"
                return f"❌ '{cleaned_tag}' isn't a known tag."

        problem = recommend_problem(db, user, tag=cleaned_tag, rating_range=rating_range)
        if problem is None:
            return (
                "😅 No matching unsolved problem found right now. "
                "Try a different tag or lower your min rating in /settings."
            )

        tags_str = ", ".join(problem["tags"]) if problem["tags"] else "none"
        link = f"https://codeforces.com/problemset/problem/{problem['contest_id']}/{problem['index']}"
        return (
            f"🎯 {problem['name']}\n"
            f"📊 Rating: {problem['rating']}\n"
            f"🏷️ Tags: {tags_str}\n"
            f"🔗 {link}"
        )


def _handle_contests_screen_sync(
    chat_id: int | None = None, show_all: bool = False
) -> tuple[str, InlineKeyboardMarkup]:
    """Fetch upcoming Codeforces contests and render clean one-line-per-contest screen."""
    try:
        contests = fetch_upcoming_contests()
    except (CFRateLimited, CFUnavailable):
        return build_contests_screen(
            [],
            title_label="Upcoming Contests",
            empty_hint="Codeforces is busy, try again in a minute.",
        )
    if contests is None:
        return build_contests_screen(
            [],
            title_label="Upcoming Contests",
            empty_hint="Codeforces couldn't be reached right now. Try again in a minute.",
        )

    if show_all:
        return build_contests_screen(
            contests,
            title_label="Upcoming Contests (all)",
            empty_hint="No upcoming Codeforces contests listed right now.",
        )

    user_divs = ["3", "4"]
    if chat_id is not None:
        with SessionLocal() as db:
            user = db.get(User, chat_id)
            if user is not None:
                parsed = parse_contest_divs(user.contest_divs)
                if parsed:
                    user_divs = parsed

    wanted = set(user_divs)
    filtered = [
        c
        for c in contests
        if (c.get("divs") or classify_contest(str(c.get("name") or ""))) & wanted
    ]
    divs_label = format_contest_divs(user_divs)
    return build_contests_screen(
        filtered,
        title_label=f"Upcoming {divs_label} Contests",
        empty_hint=f"No upcoming {divs_label} contests right now. Try /contests all.",
    )


def _handle_contests_sync(chat_id: int | None = None, show_all: bool = False) -> str:
    """Fetch upcoming Codeforces contests and return the formatted HTML text."""
    text, _ = _handle_contests_screen_sync(chat_id, show_all=show_all)
    return text


def _format_leaderboard(data: dict) -> str:
    """Delegate leaderboard HTML formatting to centralized app/ui.py."""
    return build_leaderboard_message(data)


def _handle_leaderboard_sync(chat_id: int) -> str:
    """Load the database leaderboard for a registered user."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return build_unregistered_screen()[0]

        data = get_leaderboard(db, chat_id)
        if data["total"] == 0:
            return "<b>🏆 Streak Leaderboard</b>\nNo active users on the board yet."
        return _format_leaderboard(data)


def _handle_syncstreak_sync(chat_id: int) -> str:
    """Poll today live, then backfill streak from solved_problems history."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return build_unregistered_screen()[0]

        try:
            poll_result = poll_user(db, user)
            cf_busy = False
        except (CFRateLimited, CFUnavailable):
            poll_result = "skipped"
            cf_busy = True
        db.refresh(user)
        if poll_result == "completed":
            today_log = db.scalar(
                select(DailyLog).where(
                    DailyLog.telegram_chat_id == chat_id,
                    DailyLog.log_date == today_ist(),
                )
            )
            if today_log is not None:
                complete_day_and_notify(db, user, today_log)
        backfill = backfill_streak(db, user)

        reply = (
            f"🔄 <b>Streak recalculated:</b> current {backfill['current_streak']} days, "
            f"longest {backfill['longest_streak']} days."
        )
        if cf_busy:
            reply += "\n⚠️ Codeforces is busy, try again in a minute."
        elif poll_result in ("skipped", "error"):
            reply += "\n⚠️ Codeforces could not be checked for today."
        return reply


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        args = list(context.args or [])
        user_data = getattr(context, "user_data", None)
        clear_onboarding_state(user_data)
        text, markup, is_html, send_bottom_kb = await asyncio.to_thread(
            _handle_start_ui_sync, update.effective_chat.id, args
        )
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML if is_html else None,
            disable_web_page_preview=True,
        )
        if send_bottom_kb:
            await update.effective_message.reply_text(
                "Quick buttons are ready at the bottom ⬇️",
                reply_markup=BOTTOM_KEYBOARD,
            )
    except Exception:
        logger.exception("Unhandled error in /start for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        user_data = getattr(context, "user_data", None)
        was_active = isinstance(user_data, dict) and OB_STATE_KEY in user_data
        mode = user_data.get(OB_MODE_KEY) if isinstance(user_data, dict) else None
        clear_onboarding_state(user_data)
        if not was_active:
            await update.effective_message.reply_text("Nothing to cancel right now.")
        elif mode == MODE_UPDATE:
            await update.effective_message.reply_text(
                "Setup canceled. Your current settings are unchanged."
            )
        else:
            await update.effective_message.reply_text(
                "Setup canceled. Send /start anytime to begin again."
            )
    except Exception:
        logger.exception("Unhandled error in /cancel for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        text, markup = await asyncio.to_thread(_handle_menu_sync, update.effective_chat.id)
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        await update.effective_message.reply_text(
            "Quick buttons are ready at the bottom ⬇️",
            reply_markup=BOTTOM_KEYBOARD,
        )
    except Exception:
        logger.exception("Unhandled error in /menu for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None:
        return
    try:
        text, markup = build_help_screen()
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        await _safe_reply_error(update, "/help")


async def keyboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None:
        return
    args = [a.strip().lower() for a in (context.args or []) if a.strip()]
    if args == ["off"]:
        await update.effective_message.reply_text(
            "Quick buttons hidden. Use /keyboard on to show them again.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    if args == ["on"]:
        await update.effective_message.reply_text(
            "Quick buttons are ready at the bottom ⬇️",
            reply_markup=BOTTOM_KEYBOARD,
        )
        return
    await update.effective_message.reply_text(
        "Use <code>/keyboard on</code> to show the bottom buttons or "
        "<code>/keyboard off</code> to hide them.",
        parse_mode=ParseMode.HTML,
    )


async def register_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    chat_id = update.effective_chat.id
    try:
        args = context.args or []
        if len(args) != 1 or not args[0].strip():
            is_reg = await asyncio.to_thread(_check_registered_sync, chat_id)
            if not is_reg:
                text, markup = build_unregistered_screen()
                await update.effective_message.reply_text(
                    text, reply_markup=markup, parse_mode=ParseMode.HTML
                )
            else:
                await update.effective_message.reply_text(
                    "ℹ️ Usage: <code>/register your_codeforces_handle</code>",
                    parse_mode=ParseMode.HTML,
                )
            return

        handle = args[0].strip()
        result = await asyncio.to_thread(_verify_onboarding_handle_sync, chat_id, handle)
        outcome = result["outcome"]
        if outcome == "already_mine":
            safe_handle = html.escape(str(result["handle"]))
            await update.effective_message.reply_text(
                f"✅ You're already registered with handle <b>{safe_handle}</b>.",
                parse_mode=ParseMode.HTML,
            )
            return
        if outcome == "taken":
            await update.effective_message.reply_text(
                "That Codeforces handle is already registered by another account. Please try a different handle."
            )
            return
        if outcome == "not_found":
            safe_handle = html.escape(handle)
            await update.effective_message.reply_text(
                f"Couldn't find '{safe_handle}' on Codeforces. Please check the spelling and try /register again.",
                parse_mode=ParseMode.HTML,
            )
            return
        if outcome == "error":
            await update.effective_message.reply_text(
                "Codeforces is busy, try again in a minute."
            )
            return

        user_data = getattr(context, "user_data", None)
        canonical = str(result["handle"])
        rating = result["rating"]
        if isinstance(user_data, dict):
            user_data.pop(OB_ANSWERS_KEY, None)
            user_data[OB_MODE_KEY] = MODE_SWITCH if result["is_existing_user"] else MODE_CREATE
            user_data[OB_STATE_KEY] = STATE_CONFIRM_HANDLE
            user_data[OB_TRIES_KEY] = 0
            user_data[OB_CANDIDATE_KEY] = {
                "handle": canonical,
                "rating": rating,
                "min_rating": int(result["min_rating"]),
            }
        text, markup = build_onboarding_confirm_screen(canonical, rating)
        await update.effective_message.reply_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    except Exception:
        logger.exception("Unhandled error in /register for chat_id=%s", chat_id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


async def _safe_reply_error(update: Update, log_label: str) -> None:
    """Log the full exception traceback and send a friendly reply without cascading crashes."""
    chat_id = update.effective_chat.id if update.effective_chat is not None else None
    logger.exception("Unhandled error in %s for chat_id=%s", log_label, chat_id)
    if update.effective_message is None:
        return
    try:
        await update.effective_message.reply_text("Something went wrong, please try again.")
    except Exception:
        logger.exception("Failed sending fallback error reply in %s for chat_id=%s", log_label, chat_id)


async def _global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log full tracebacks for any unhandled PTB error."""
    err = context.error
    if err is not None:
        logger.error("Unhandled Telegram application error", exc_info=err)
    else:
        logger.error("Unhandled Telegram application error (no exception object)")


async def _safe_reply_error(update: Update, log_label: str) -> None:
    """Log the full exception traceback and send a friendly one-line reply with Home button."""
    chat_id = update.effective_chat.id if update.effective_chat is not None else None
    logger.exception("Unhandled error in %s for chat_id=%s", log_label, chat_id)
    if update.effective_message is None:
        return
    try:
        text, markup = build_error_screen()
        await update.effective_message.reply_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML
        )
    except Exception:
        logger.exception("Failed sending fallback error reply in %s for chat_id=%s", log_label, chat_id)


async def _global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log full tracebacks for any unhandled PTB error."""
    err = context.error
    if err is not None:
        logger.error("Unhandled Telegram application error", exc_info=err)
    else:
        logger.error("Unhandled Telegram application error (no exception object)")


async def streak_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        is_reg = await asyncio.to_thread(_check_registered_sync, update.effective_chat.id)
        if not is_reg:
            text, markup = build_unregistered_screen()
            await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
            return
        reply, milestone_text = await asyncio.to_thread(
            _handle_streak_with_milestone_sync, update.effective_chat.id
        )
        await update.effective_message.reply_text(
            reply, reply_markup=build_streak_card_markup(), parse_mode=ParseMode.HTML
        )
        if milestone_text is not None:
            await update.effective_message.reply_text(
                milestone_text, parse_mode=ParseMode.HTML
            )
    except Exception:
        await _safe_reply_error(update, "/streak")


async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        args = context.args or []
        if not args:
            text, markup = await asyncio.to_thread(
                _handle_settings_home_ui_sync, update.effective_chat.id
            )
            await update.effective_message.reply_text(
                text,
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
            return
        is_reg = await asyncio.to_thread(_check_registered_sync, update.effective_chat.id)
        if not is_reg:
            text, markup = build_unregistered_screen()
            await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
            return
        reply = await asyncio.to_thread(_handle_settings_sync, update.effective_chat.id, args)
        await update.effective_message.reply_text(html.escape(reply), parse_mode=ParseMode.HTML)
    except Exception:
        logger.exception("Unhandled error in /settings for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


async def recommend_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        is_reg = await asyncio.to_thread(_check_registered_sync, update.effective_chat.id)
        if not is_reg:
            text, markup = build_unregistered_screen()
            await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
            return
        tag, rating_range, parse_err = _parse_recommend_args(context.args)
        if parse_err is not None:
            await update.effective_message.reply_text(
                f"❌ {html.escape(parse_err)}",
                parse_mode=ParseMode.HTML,
            )
            return
        text, markup = await asyncio.to_thread(
            _handle_recommend_ui_sync,
            update.effective_chat.id,
            tag,
            rating_range,
        )
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        logger.exception("Unhandled error in /recommend for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


async def contests_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        is_reg = await asyncio.to_thread(_check_registered_sync, update.effective_chat.id)
        if not is_reg:
            text, markup = build_unregistered_screen()
            await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
            return
        args = [arg.strip().lower() for arg in (context.args or []) if arg.strip()]
        if args and args != ["all"]:
            await update.effective_message.reply_text("Usage: /contests or /contests all")
            return
        show_all = args == ["all"]
        reply, markup = await asyncio.to_thread(
            _handle_contests_screen_sync, update.effective_chat.id, show_all
        )
        await update.effective_message.reply_text(
            reply,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        await _safe_reply_error(update, "/contests")


async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        is_reg = await asyncio.to_thread(_check_registered_sync, update.effective_chat.id)
        if not is_reg:
            text, markup = build_unregistered_screen()
            await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
            return
        reply = await asyncio.to_thread(_handle_leaderboard_sync, update.effective_chat.id)
        await update.effective_message.reply_text(
            reply, reply_markup=build_leaderboard_markup(), parse_mode=ParseMode.HTML
        )
    except Exception:
        await _safe_reply_error(update, "/leaderboard")


async def syncstreak_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        is_reg = await asyncio.to_thread(_check_registered_sync, update.effective_chat.id)
        if not is_reg:
            text, markup = build_unregistered_screen()
            await update.effective_message.reply_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML
            )
            return
        reply = await asyncio.to_thread(_handle_syncstreak_sync, update.effective_chat.id)
        await update.effective_message.reply_text(reply, parse_mode=ParseMode.HTML)
    except Exception:
        logger.exception("Unhandled error in /syncstreak for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


def _check_registered_sync(chat_id: int) -> bool:
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        return user is not None and bool(user.cf_handle)


async def _handle_onboarding_handle_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE, raw_text: str
) -> None:
    """Verify a typed Codeforces handle during onboarding with max-3 retry handling."""
    chat_id = update.effective_chat.id
    user_data = context.user_data
    handle = raw_text.strip()

    if not handle or " " in handle or len(handle) > 64:
        tries = int(user_data.get(OB_TRIES_KEY, 0)) + 1
        user_data[OB_TRIES_KEY] = tries
        if tries >= MAX_HANDLE_TRIES:
            clear_onboarding_state(user_data)
            await update.effective_message.reply_text(
                "Still couldn't find a valid handle after 3 tries. Send /start when you're ready to try again."
            )
            return
        left = MAX_HANDLE_TRIES - tries
        word = "try" if left == 1 else "tries"
        prompt, markup = build_onboarding_ask_handle_screen(
            f"That doesn't look like a valid Codeforces username. Please type it again ({left} {word} left)."
        )
        await update.effective_message.reply_text(prompt, reply_markup=markup)
        return

    result = await asyncio.to_thread(_verify_onboarding_handle_sync, chat_id, handle)
    outcome = result["outcome"]

    if outcome == "error":
        prompt, markup = build_onboarding_ask_handle_screen(
            "Codeforces is busy, try again in a minute."
        )
        await update.effective_message.reply_text(prompt, reply_markup=markup)
        return

    if outcome == "taken":
        prompt, markup = build_onboarding_ask_handle_screen(
            "That Codeforces handle is already registered by another account. Please type a different handle."
        )
        await update.effective_message.reply_text(prompt, reply_markup=markup)
        return

    if outcome == "already_mine":
        clear_onboarding_state(user_data)
        safe_handle = html.escape(str(result["handle"]))
        await update.effective_message.reply_text(
            f"✅ You're already registered with handle <b>{safe_handle}</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if outcome == "not_found":
        tries = int(user_data.get(OB_TRIES_KEY, 0)) + 1
        user_data[OB_TRIES_KEY] = tries
        if tries >= MAX_HANDLE_TRIES:
            clear_onboarding_state(user_data)
            await update.effective_message.reply_text(
                "Still couldn't find that handle after 3 tries. Send /start when you're ready to try again."
            )
            return
        left = MAX_HANDLE_TRIES - tries
        word = "try" if left == 1 else "tries"
        safe_handle = html.escape(handle)
        prompt, markup = build_onboarding_ask_handle_screen(
            f"Couldn't find <b>{safe_handle}</b> on Codeforces. Please check the spelling and type it again ({left} {word} left)."
        )
        await update.effective_message.reply_text(
            prompt, reply_markup=markup, parse_mode=ParseMode.HTML
        )
        return

    canonical = str(result["handle"])
    rating = result["rating"]
    user_data.pop(OB_ANSWERS_KEY, None)
    user_data[OB_STATE_KEY] = STATE_CONFIRM_HANDLE
    user_data[OB_CANDIDATE_KEY] = {
        "handle": canonical,
        "rating": rating,
        "min_rating": int(result["min_rating"]),
    }
    text, markup = build_onboarding_confirm_screen(canonical, rating)
    await update.effective_message.reply_text(
        text, reply_markup=markup, parse_mode=ParseMode.HTML
    )


def _handle_status_sync() -> str:
    with SessionLocal() as db:
        return build_admin_status_card(get_system_status(db))


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Hidden admin-only /status command; silently ignores everyone else."""
    if update.effective_chat is None or update.effective_message is None:
        return
    admin_id = get_admin_chat_id()
    if admin_id is None or update.effective_chat.id != admin_id:
        return
    try:
        card = await asyncio.to_thread(_handle_status_sync)
        await update.effective_message.reply_text(card, parse_mode=ParseMode.HTML)
    except Exception:
        await _safe_reply_error(update, "/status")


async def keyboard_tap_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle onboarding handle text input and exact persistent bottom button taps."""
    if update.effective_chat is None or update.effective_message is None:
        return
    text = update.effective_message.text or ""
    chat_id = update.effective_chat.id
    user_data = getattr(context, "user_data", None)

    try:
        if text not in PERSISTENT_BUTTON_LABELS:
            if isinstance(user_data, dict) and user_data.get(OB_STATE_KEY) == STATE_AWAIT_HANDLE:
                await _handle_onboarding_handle_text(update, context, text)
            return

        if isinstance(user_data, dict) and user_data.get(OB_STATE_KEY) == STATE_AWAIT_HANDLE:
            clear_onboarding_state(user_data)

        is_registered = await asyncio.to_thread(_check_registered_sync, chat_id)
        if not is_registered:
            unreg_text, unreg_markup = build_unregistered_screen()
            await update.effective_message.reply_text(
                unreg_text,
                reply_markup=unreg_markup,
                parse_mode=ParseMode.HTML,
            )
            return

        if text == "📋 Menu":
            reply, markup = await asyncio.to_thread(_handle_menu_sync, chat_id)
            await update.effective_message.reply_text(
                reply, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True
            )
        elif text == "📊 Streak":
            await streak_command(update, context)
        elif text == "💡 Recommend":
            reply, markup = await asyncio.to_thread(_handle_recommend_ui_sync, chat_id, None)
            await update.effective_message.reply_text(
                reply, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True
            )
        elif text == "🏆 Leaderboard":
            await leaderboard_command(update, context)
        elif text == "📅 Contests":
            reply = await asyncio.to_thread(_handle_contests_sync, chat_id, False)
            await update.effective_message.reply_text(
                reply, parse_mode=ParseMode.HTML, disable_web_page_preview=True
            )
        elif text == "⚙️ Settings":
            reply, markup = await asyncio.to_thread(_handle_settings_home_ui_sync, chat_id)
            await update.effective_message.reply_text(
                reply, reply_markup=markup, parse_mode=ParseMode.HTML
            )
    except Exception:
        logger.exception("Unhandled error in keyboard_tap_handler for chat_id=%s", chat_id)
        await update.effective_message.reply_text("Something went wrong, please try again.")


def build_application(force_ipv4: bool = False) -> Application:
    """Create and configure the python-telegram-bot Application with command and UI handlers."""
    builder = Application.builder().token(settings.telegram_bot_token)

    if force_ipv4:
        # Bind local_address to 0.0.0.0 to force IPv4 when IPv6 is unreachable.
        request = HTTPXRequest(
            connect_timeout=30,
            read_timeout=30,
            write_timeout=30,
            pool_timeout=30,
            httpx_kwargs={"transport": httpx.AsyncHTTPTransport(local_address="0.0.0.0")},
        )
        get_updates_request = HTTPXRequest(
            connect_timeout=30,
            read_timeout=30,
            write_timeout=30,
            pool_timeout=30,
            httpx_kwargs={"transport": httpx.AsyncHTTPTransport(local_address="0.0.0.0")},
        )
        builder = builder.request(request).get_updates_request(get_updates_request)
    else:
        builder = (
            builder.connect_timeout(30)
            .read_timeout(30)
            .write_timeout(30)
            .pool_timeout(30)
        )

    application = builder.build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("menu", menu_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("keyboard", keyboard_command))
    application.add_handler(CommandHandler("register", register_command))
    application.add_handler(CommandHandler("streak", streak_command))
    application.add_handler(CommandHandler("syncstreak", syncstreak_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("recommend", recommend_command))
    application.add_handler(CommandHandler("contests", contests_command))
    application.add_handler(CommandHandler("leaderboard", leaderboard_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, keyboard_tap_handler))
    application.add_error_handler(_global_error_handler)
    return application
