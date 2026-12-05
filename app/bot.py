"""Telegram bot command handlers and Application builder."""

import asyncio
import logging

import httpx
from sqlalchemy import delete, func, select
from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes
from telegram.request import HTTPXRequest

from app.cache import known_tags, recommend_problem
from app.callbacks import (
    _load_main_menu_for_user,
    _recommend_screen_for_user,
    handle_callback,
)
from app.codeforces import classify_contest, fetch_upcoming_contests, verify_handle
from app.config import PUBLIC_URL, settings
from app.contests import format_duration
from app.database import SessionLocal
from app.leaderboard import get_leaderboard
from app.models import DailyLog, ProblemCache, SolvedProblem, User
from app.poller import poll_user, seed_history
from app.streak_backfill import backfill_streak
from app.timeutils import today_ist
from app.ui import (
    build_buddy_request_screen,
    build_settings_home,
    build_unregistered_screen,
)
from app.user_settings import (
    describe_interval,
    format_contest_divs,
    format_minute,
    get_settings,
    parse_contest_divs,
    set_buddy_chat_id,
    set_count_attempts,
    set_count_repeats,
    set_daily_target,
    set_min_rating,
    verify_buddy_token,
)

logger = logging.getLogger(__name__)
# Suppress httpx/httpcore INFO logs so Telegram bot token URLs are never printed.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def _handle_start_sync(chat_id: int) -> str:
    """Handle /start DB state and build the welcome reply."""
    text, _, _ = _handle_start_ui_sync(chat_id, args=[])
    return text


def _handle_start_ui_sync(
    chat_id: int, args: list[str]
) -> tuple[str, InlineKeyboardMarkup | None, bool]:
    """Handle /start (including buddy deep-links) and return (text, markup, is_html)."""
    if len(args) == 1 and args[0].startswith("buddy_"):
        inviter_chat_id = verify_buddy_token(args[0])
        if inviter_chat_id is None:
            return "❌ That buddy invite link is invalid or expired.", None, False
        if inviter_chat_id == chat_id:
            return (
                "ℹ️ You can't accept your own buddy invite. Send this link to a friend instead!",
                None,
                False,
            )
        with SessionLocal() as db:
            inviter = db.get(User, inviter_chat_id)
            if inviter is None or not inviter.is_active or not inviter.cf_handle:
                return "⚠️ That buddy invite is no longer valid.", None, False
            text, markup = build_buddy_request_screen(inviter.cf_handle, inviter_chat_id)
            return text, markup, True

    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is not None and user.cf_handle:
            user.is_active = True
            db.commit()
            menu_text, menu_markup = _load_main_menu_for_user(db, user)
            welcome = "👋 <b>Welcome back! Your GrindSolve streak tracker is active again.</b>\n\n"
            return welcome + menu_text, menu_markup, True

    return (
        "👋 Welcome to GrindSolve!\n"
        "I track your daily Codeforces solves (IST) to keep your streak alive.\n"
        "Link your handle, set your daily goal, and open /menu anytime.\n\n"
        "Commands:\n"
        "/register <handle> — link your Codeforces handle\n"
        "/menu — open the interactive menu\n"
        "/streak — check today's progress and streak\n"
        "/syncstreak — recalculate streak from your solved history\n"
        "/recommend [tag] — get a recommended unsolved problem\n"
        "/contests — upcoming contests for your divisions\n"
        "/leaderboard — view the streak leaderboard\n"
        "/settings — view or update your rules\n"
        "/help — list all commands",
        None,
        False,
    )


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
        return build_settings_home(user)


def _handle_recommend_ui_sync(
    chat_id: int, tag: str | None
) -> tuple[str, InlineKeyboardMarkup]:
    """Build interactive /recommend problem HTML screen or /register instructions."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return build_unregistered_screen()
        return _recommend_screen_for_user(db, user, tag=tag)


def _help_text() -> str:
    return (
        "🤖 GrindSolve Commands\n\n"
        "/menu — open interactive menu & buttons\n"
        "/register <handle> — link or change your Codeforces handle\n"
        "/streak — check today's progress and streak\n"
        "/syncstreak — recalculate streak from solved history\n"
        "/recommend [tag] — get an unsolved problem recommendation\n"
        "/contests [all] — upcoming contests\n"
        "/leaderboard — view the streak leaderboard\n"
        "/settings — open interactive settings (or pass subcommands)\n"
        "/help — show this help message"
    )


def _handle_register_sync(chat_id: int, handle: str) -> str:
    """Validate handle with Codeforces, register/update user, and seed solve history."""
    with SessionLocal() as db:
        existing_user = db.get(User, chat_id)
        if (
            existing_user is not None
            and existing_user.cf_handle
            and existing_user.cf_handle.lower() == handle.lower()
        ):
            return f"✅ You're already registered with handle {existing_user.cf_handle}."

        other_owner = db.scalar(
            select(User).where(
                func.lower(User.cf_handle) == handle.lower(),
                User.telegram_chat_id != chat_id,
            )
        )
        if other_owner is not None:
            return f"⚠️ Handle '{handle}' is already linked to another chat."

    # Check Codeforces before touching the database.
    status = verify_handle(handle)
    if status == "not_found":
        return f"❌ Codeforces handle '{handle}' does not exist."
    if status == "error":
        return "⚠️ Codeforces isn't responding right now. Please try again in a minute."

    with SessionLocal() as db:
        user = db.get(User, chat_id)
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
            return "⚠️ Couldn't load your Codeforces history right now. Please try /register again in a minute."

        loaded_count = (
            db.scalar(
                select(func.count())
                .select_from(SolvedProblem)
                .where(SolvedProblem.telegram_chat_id == chat_id)
            )
            or 0
        )
        backfill = backfill_streak(db, user)
        return (
            f"✅ Registered as {handle}! Loaded {loaded_count} solved problems. "
            f"Your streak so far: {backfill['current_streak']} days 🔥"
        )


def _handle_streak_sync(chat_id: int) -> str:
    """Poll Codeforces live for this user and return today's streak summary."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return "ℹ️ You aren't registered yet. Use /register <handle> first."

        poll_result = poll_user(db, user)
        db.refresh(user)

        today_log = db.scalar(
            select(DailyLog).where(
                DailyLog.telegram_chat_id == chat_id,
                DailyLog.log_date == today_ist(),
            )
        )
        today_status = today_log.status if today_log is not None else "PENDING"
        solved_today = today_log.problems_solved_count if today_log is not None else 0

        reply = (
            f"🔥 Current streak: {user.current_streak}\n"
            f"🏆 Longest streak: {user.longest_streak}\n"
            f"📅 Today ({today_status}): solved {solved_today} of {user.daily_target}"
        )
        if poll_result in ("skipped", "error"):
            reply += "\n⚠️ Codeforces couldn't be checked right now; numbers may be slightly behind."
        return reply


def _format_settings(user: User) -> str:
    """Render the current user settings and usage instructions."""
    min_rating = "0 (no minimum)" if user.min_rating == 0 else str(user.min_rating)
    buddy = str(user.buddy_chat_id) if user.buddy_chat_id is not None else "not set"
    repeats = "on" if user.count_repeats else "off"
    attempts = "on" if user.count_attempts else "off"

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
        f"⚙️ Settings for {user.cf_handle}:\n"
        f"• Daily target: {user.daily_target}\n"
        f"• Minimum rating: {min_rating}\n"
        f"• Buddy chat ID: {buddy}\n"
        f"• Count repeats: {repeats}\n"
        f"• Count attempts: {attempts}\n"
        f"• Reminders: {rem_state} ({rem_start} IST, {rem_interval})\n"
        f"• Final call: {fc_state}\n"
        f"• Contest alerts: {ca_state} ({ca_divs}; {ca_timing})\n\n"
        "Update with:\n"
        "/settings target <1-10>\n"
        "/settings minrating <0 or 800-3500>\n"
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

        if len(args) != 2:
            return (
                "❌ Invalid command format.\n"
                "Use /settings to see all options and usage."
            )

        subcmd = args[0].lower()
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


def _handle_recommend_sync(chat_id: int, tag: str | None) -> str:
    """Recommend one unsolved Codeforces problem matching user settings and optional tag."""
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

        problem = recommend_problem(db, user, tag=cleaned_tag)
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


def _handle_contests_sync(chat_id: int | None = None, show_all: bool = False) -> str:
    """Fetch upcoming Codeforces contests and format up to 5 matching the user's divisions."""
    contests = fetch_upcoming_contests()
    if contests is None:
        return "⚠️ Codeforces couldn't be reached right now. Please try again in a minute."

    if show_all:
        filtered = contests
        if not filtered:
            return "📅 There are no upcoming Codeforces contests listed right now."
        lines = ["🏆 Upcoming Codeforces contests (all):"]
    else:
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
        if not filtered:
            return (
                f"📅 There are no upcoming {divs_label} contests listed right now.\n"
                "Use /contests all to see all upcoming contests."
            )
        lines = [f"🏆 Upcoming {divs_label} contests:"]

    for c in filtered[:5]:
        start_str = c["start"].strftime("%a, %d %b, %I:%M %p IST")
        dur_str = format_duration(int(c.get("duration_minutes") or 0))
        link = f"https://codeforces.com/contest/{c['id']}"
        lines.append(f"\n• {c['name']}\n  🕒 {start_str} ({dur_str})\n  🔗 {link}")
    return "\n".join(lines)


def _format_leaderboard(data: dict) -> str:
    """Format leaderboard rows as plain text (safe for handles with underscores)."""
    medals = {1: "🥇 ", 2: "🥈 ", 3: "🥉 "}
    lines = ["🏆 Streak Leaderboard"]

    for row in data["top"]:
        prefix = medals.get(row["rank"], "")
        done_icon = "✅" if row["done_today"] else "⏳"
        lines.append(
            f"{prefix}{row['rank']}. {row['cf_handle']} - {row['current_streak']} day streak {done_icon}"
        )

    if data["total"] == 1:
        lines.append("")
        lines.append("You're the only one on the board so far — share the bot with friends!")
    elif data["me"] is not None and data["me"]["rank"] > 10:
        me = data["me"]
        lines.append("")
        lines.append(
            f"You: #{me['rank']} of {data['total']} - {me['current_streak']} day streak"
        )

    return "\n".join(lines)


def _handle_leaderboard_sync(chat_id: int) -> str:
    """Load the database leaderboard for a registered user."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return "ℹ️ You aren't registered yet. Use /register <handle> first."

        data = get_leaderboard(db, chat_id)
        if data["total"] == 0:
            return "🏆 Streak Leaderboard\nNo active users on the board yet."
        return _format_leaderboard(data)


def _handle_syncstreak_sync(chat_id: int) -> str:
    """Poll today live, then backfill streak from solved_problems history."""
    with SessionLocal() as db:
        user = db.get(User, chat_id)
        if user is None or not user.cf_handle:
            return "ℹ️ You aren't registered yet. Use /register <handle> first."

        poll_result = poll_user(db, user)
        db.refresh(user)
        backfill = backfill_streak(db, user)

        reply = (
            f"🔄 Streak recalculated: current {backfill['current_streak']} days, "
            f"longest {backfill['longest_streak']} days."
        )
        if poll_result in ("skipped", "error"):
            reply += "\n⚠️ Codeforces could not be checked for today."
        return reply


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        args = list(context.args or [])
        text, markup, is_html = await asyncio.to_thread(
            _handle_start_ui_sync, update.effective_chat.id, args
        )
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML if is_html else None,
            disable_web_page_preview=True,
        )
    except Exception:
        logger.exception("Unhandled error in /start for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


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
    except Exception:
        logger.exception("Unhandled error in /menu for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is None:
        return
    await update.effective_message.reply_text(_help_text())


async def register_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        args = context.args or []
        if len(args) != 1 or not args[0].strip():
            await update.effective_message.reply_text("ℹ️ Usage: /register your_codeforces_handle")
            return
        handle = args[0].strip()
        reply = await asyncio.to_thread(_handle_register_sync, update.effective_chat.id, handle)
        await update.effective_message.reply_text(reply)
    except Exception:
        logger.exception("Unhandled error in /register for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


async def streak_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        reply = await asyncio.to_thread(_handle_streak_sync, update.effective_chat.id)
        await update.effective_message.reply_text(reply)
    except Exception:
        logger.exception("Unhandled error in /streak for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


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
        reply = await asyncio.to_thread(_handle_settings_sync, update.effective_chat.id, args)
        await update.effective_message.reply_text(reply)
    except Exception:
        logger.exception("Unhandled error in /settings for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


async def recommend_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        tag = " ".join(context.args).strip() if context.args else None
        text, markup = await asyncio.to_thread(
            _handle_recommend_ui_sync, update.effective_chat.id, tag
        )
        await update.effective_message.reply_text(
            text,
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception:
        logger.exception("Unhandled error in /recommend for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


async def contests_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    args = [arg.strip().lower() for arg in (context.args or []) if arg.strip()]
    if args and args != ["all"]:
        await update.effective_message.reply_text("Usage: /contests or /contests all")
        return
    show_all = args == ["all"]
    try:
        reply = await asyncio.to_thread(_handle_contests_sync, update.effective_chat.id, show_all)
        await update.effective_message.reply_text(reply)
    except Exception:
        logger.exception("Unhandled error in /contests for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        reply = await asyncio.to_thread(_handle_leaderboard_sync, update.effective_chat.id)
        await update.effective_message.reply_text(reply)
    except Exception:
        logger.exception("Unhandled error in /leaderboard for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


async def syncstreak_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_message is None:
        return
    try:
        reply = await asyncio.to_thread(_handle_syncstreak_sync, update.effective_chat.id)
        await update.effective_message.reply_text(reply)
    except Exception:
        logger.exception("Unhandled error in /syncstreak for chat_id=%s", update.effective_chat.id)
        await update.effective_message.reply_text("⚠️ Something went wrong, try again.")


def build_application(force_ipv4: bool = False) -> Application:
    """Create and configure the python-telegram-bot Application with command handlers."""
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
    application.add_handler(CommandHandler("menu", menu_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("register", register_command))
    application.add_handler(CommandHandler("streak", streak_command))
    application.add_handler(CommandHandler("syncstreak", syncstreak_command))
    application.add_handler(CommandHandler("settings", settings_command))
    application.add_handler(CommandHandler("recommend", recommend_command))
    application.add_handler(CommandHandler("contests", contests_command))
    application.add_handler(CommandHandler("leaderboard", leaderboard_command))
    application.add_handler(CallbackQueryHandler(handle_callback))
    return application
