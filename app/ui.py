"""Centralized Telegram UI design system: all HTML message templates and keyboards.

Presentation-only module. No database, network, streak, or reminder-timing logic lives here.
All user-provided and Codeforces-provided strings are escaped with html.escape().
"""

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
import hashlib
import html
from typing import Any
from urllib.parse import quote

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from app.models import User
from app.onboarding import Q1_OPTIONS, Q2_OPTIONS, Q3_OPTIONS
from app.timeutils import IST, now_ist as current_now_ist
from app.user_settings import (
    ALLOWED_DIVS,
    RATING_PRESETS,
    RECOMMEND_PRESETS,
    describe_interval,
    describe_recommend_range,
    effective_recommend_bounds,
    format_contest_divs,
    format_minute,
    get_settings,
)

MAX_MESSAGE_LENGTH = 4000
MILESTONES: list[int] = [7, 14, 30, 50, 100, 200, 365]
PROGRESS_MILESTONES: tuple[int, ...] = (7, 30, 100)
WEEKDAY_INITIALS = ("M", "T", "W", "T", "F", "S", "S")

_MILESTONE_BLURBS: dict[int, str] = {
    7: "One full week of consistent problem solving.",
    14: "Two straight weeks — the habit is sticking!",
    30: "Thirty days unbroken. Serious consistency.",
    50: "Fifty days! Halfway to triple digits.",
    100: "100 days in a row. Triple-digit club!",
    200: "200 consecutive days of daily practice.",
    365: "A full year without missing a day. Legendary!",
}

INTERVAL_CHIPS: list[tuple[int, str]] = [
    (30, "30m"),
    (60, "1h"),
    (90, "1.5h"),
    (120, "2h"),
    (180, "3h"),
]

CONTEST_DIV_CHIPS: dict[str, str] = {
    "1": "Div. 1",
    "2": "Div. 2",
    "3": "Div. 3",
    "4": "Div. 4",
    "edu": "Educational",
    "other": "Other",
}

PERSISTENT_BUTTON_LABELS: tuple[str, ...] = (
    "📋 Menu",
    "📊 Streak",
    "💡 Recommend",
    "🏆 Leaderboard",
    "📅 Contests",
    "⚙️ Settings",
)

BOTTOM_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📋 Menu", "📊 Streak"],
        ["💡 Recommend", "🏆 Leaderboard"],
        ["📅 Contests", "⚙️ Settings"],
    ],
    resize_keyboard=True,
    is_persistent=True,
    input_field_placeholder="Tap a button or type a command",
)


# ---------------------------------------------------------------------------
# Pure formatting primitives
# ---------------------------------------------------------------------------

def _safe_int(value: object, default: int = 0) -> int:
    """Convert numeric values safely to int, falling back to `default` on None/invalid."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _to_ist(dt: datetime | None) -> datetime:
    """Ensure a datetime is timezone-aware in IST, falling back to current IST time if None."""
    if dt is None:
        return current_now_ist()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _clamp_message(text: str, limit: int = MAX_MESSAGE_LENGTH - 1) -> str:
    """Keep outgoing HTML messages strictly under Telegram's 4000-char limit."""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _variant_index(chat_id: int, day: date, count: int = 4) -> int:
    """Choose a deterministic variant index in [0, count) from (chat_id, day)."""
    digest = hashlib.sha256(f"{chat_id}:{day.isoformat()}".encode("utf-8")).digest()
    return digest[0] % count


def _card(title_emoji: str, title: str, body: str) -> str:
    """Render the standard card layout: bold emoji title, blank line, short body."""
    return _clamp_message(f"{title_emoji} <b>{title}</b>\n\n{body}")


def _nav_row(back_callback: str | None = None, *, include_home: bool = True) -> list[InlineKeyboardButton]:
    """Build standard Back / Home navigation row."""
    row: list[InlineKeyboardButton] = []
    if back_callback:
        row.append(InlineKeyboardButton("⬅️ Back", callback_data=back_callback))
    if include_home:
        row.append(InlineKeyboardButton("🏠 Home", callback_data="m:home"))
    return row


def progress_bar(done: int | None, target: int | None, width: int = 10) -> str:
    """Render a fixed-width progress bar string such as '▰▰▰▱▱▱▱▱▱▱ 1/3'."""
    safe_done = max(0, _safe_int(done, 0))
    safe_target = max(0, _safe_int(target, 0))
    safe_width = max(1, _safe_int(width, 10))

    if safe_target == 0:
        filled = safe_width if safe_done > 0 else 0
    elif safe_done >= safe_target:
        filled = safe_width
    else:
        filled = min(safe_width, max(0, (safe_done * safe_width) // safe_target))

    bar = "▰" * filled + "▱" * (safe_width - filled)
    return f"{bar} {safe_done}/{safe_target}"


def next_milestone_target(current_streak: int | None) -> int:
    """Return the next streak milestone among (7, 30, 100), or next hundred above 100."""
    streak = max(0, _safe_int(current_streak, 0))
    for target in PROGRESS_MILESTONES:
        if streak < target:
            return target
    return ((streak // 100) + 1) * 100


def milestone_progress_bar(current_streak: int | None, width: int = 7) -> str:
    """Render compact progress bar toward the next milestone (7, 30, 100, ...)."""
    streak = max(0, _safe_int(current_streak, 0))
    target = next_milestone_target(streak)
    return progress_bar(streak, target, width=width)


def week_strip(statuses: Sequence[str | None], *, today: date | None = None) -> str:
    """Render 7-day status emoji strip with weekday initials above."""
    raw = list(statuses)[-7:]
    if len(raw) < 7:
        raw = [None] * (7 - len(raw)) + raw

    icon_map = {"COMPLETED": "✅", "MISSED": "❌"}
    icons = "".join(icon_map.get(st or "", "⬜") for st in raw)

    if today is None:
        header = " ".join(WEEKDAY_INITIALS)
    else:
        start_day = today - timedelta(days=6)
        header = " ".join(
            WEEKDAY_INITIALS[(start_day + timedelta(days=offset)).weekday()]
            for offset in range(7)
        )
    return f"{header}\n{icons}"


def mon_to_sun_strip(status_by_date: dict[date, str | None], today: date) -> str:
    """Render the current week Mon..Sun row using ✅ solved, ❌ missed, ⬜ upcoming/pending."""
    monday = today - timedelta(days=today.weekday())
    icon_map = {"COMPLETED": "✅", "MISSED": "❌"}
    cells: list[str] = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        if day > today:
            cells.append("⬜")
        else:
            st = status_by_date.get(day) or ""
            cells.append(icon_map.get(st, "⬜"))
    return f"{' '.join(WEEKDAY_INITIALS)}\n{''.join(cells)}"


def time_left_text(now_ist: datetime | None) -> str:
    """Format time remaining until midnight IST as e.g. '5h 20m left today'."""
    current = _to_ist(now_ist)
    next_midnight = datetime.combine(current.date() + timedelta(days=1), time.min, tzinfo=IST)
    total_minutes = max(0, int((next_midnight - current).total_seconds() // 60))
    hours, minutes = divmod(total_minutes, 60)
    if hours > 0 and minutes > 0:
        return f"{hours}h {minutes}m left today"
    if hours > 0:
        return f"{hours}h left today"
    return f"{minutes}m left today"


def format_ist_time(minute: int | None, fallback: int = 1080) -> str:
    """Format minutes past midnight IST as '6:00 PM' safely."""
    safe_min = fallback if minute is None else _safe_int(minute, fallback)
    if safe_min < 0 or safe_min >= 1440:
        safe_min = fallback
    return format_minute(safe_min)


# ---------------------------------------------------------------------------
# Pure message builders (notifications, streak, onboarding, help, errors)
# ---------------------------------------------------------------------------

def welcome_message() -> str:
    """Short 3-line welcome for a brand new unregistered user (no buddy)."""
    return _clamp_message(
        "Welcome to GrindSolve! I help you build a daily Codeforces streak.\n"
        "I check your Codeforces solves automatically and remind you before midnight IST.\n"
        "Setup takes under a minute."
    )


def onboarding_ask_handle_message() -> str:
    return "What's your Codeforces username? Just type it."


def onboarding_confirm_handle_message(handle: str, rating: int | None) -> str:
    safe_handle = html.escape(str(handle or ""))
    rating_label = str(rating) if isinstance(rating, int) and not isinstance(rating, bool) else "unrated"
    return _clamp_message(f"Found: <b>{safe_handle}</b> (rating {rating_label}). Is this you?")


def onboarding_setup_choice_message() -> str:
    return "How would you like to set things up?"


def onboarding_all_set_message(
    handle: str,
    daily_target: int,
    reminder_start_minute: int,
    final_call_minute: int,
    min_rating: int,
) -> str:
    """Build 3 plain-English lines summarizing setup with IST times like '6:00 PM'."""
    safe_handle = html.escape(str(handle or "coder"))
    prob_word = "problem" if daily_target == 1 else "problems"
    start_str = format_ist_time(reminder_start_minute, 1080)
    final_str = format_ist_time(final_call_minute, 1320)
    rating_str = "any rating" if min_rating == 0 else f"problems rated {min_rating}+"
    return _clamp_message(
        f"You're all set, {safe_handle}!\n"
        f"{daily_target} {prob_word} a day, reminders from {start_str} IST, "
        f"final call at {final_str} IST, counting {rating_str}.\n"
        "You can change everything anytime in /settings."
    )


def streak_message(
    handle: str | None,
    current_streak: int | None,
    longest_streak: int | None,
    solved_today: int | None,
    daily_target: int | None,
    today_status: str | None,
    week_statuses: Sequence[str | None] | None,
    now_ist: datetime | None,
    *,
    status_by_date: dict[date, str | None] | None = None,
    warning: str | None = None,
) -> str:
    """Build the clean HTML Streak Card with milestone progress bar and Mon–Sun row."""
    safe_handle = html.escape(str(handle or "coder"))
    goal = max(1, _safe_int(daily_target, 1))
    solved = max(0, _safe_int(solved_today, 0))
    cur = max(0, _safe_int(current_streak, 0))
    best = max(cur, _safe_int(longest_streak, 0))
    current = _to_ist(now_ist)
    today = current.date()
    next_ms = next_milestone_target(cur)
    ms_bar = milestone_progress_bar(cur, width=7)

    if status_by_date is not None:
        strip = mon_to_sun_strip(status_by_date, today)
    else:
        strip = week_strip(week_statuses or (), today=today)

    done_mark = "✅" if (today_status or "") == "COMPLETED" else "⏳"
    lines = [
        f"Current: <b>{cur}</b> day(s) 🔥  ·  Best: <b>{best}</b>",
        f"Next goal ({next_ms}d): {ms_bar}",
        strip,
        f"Today: {done_mark} <b>{solved}/{goal}</b> solved  ·  {time_left_text(current)}",
    ]
    if warning:
        lines.append(f"⚠️ {html.escape(warning)}")
    return _card("🔥", f"{safe_handle}'s Streak", "\n".join(lines))


CF_UNREACHABLE_NOTE = (
    "I couldn't check Codeforces right now, so I can't confirm today's solve. "
    "If you've already solved, please ignore this — I'll verify as soon as I can."
)


def reminder_message(
    handle: str | None,
    solved_today: int | None,
    daily_target: int | None,
    current_streak: int | None,
    now_ist: datetime | None,
    *,
    cf_unreachable: bool = False,
) -> str:
    """Friendly short reminder showing problems left and time until midnight IST."""
    safe_handle = html.escape(str(handle or "coder"))
    goal = max(1, _safe_int(daily_target, 1))
    solved = max(0, _safe_int(solved_today, 0))
    remaining = max(1, goal - solved)
    streak = max(0, _safe_int(current_streak, 0))
    prob_word = "problem" if remaining == 1 else "problems"
    if cf_unreachable:
        return _card(
            "⏰",
            "Daily reminder",
            f"Hey {safe_handle}, {CF_UNREACHABLE_NOTE}\n"
            f"{time_left_text(now_ist)} · streak: <b>{streak}-day</b>.",
        )
    return _card(
        "⏰",
        "Daily reminder",
        f"Hey {safe_handle}, <b>{remaining} {prob_word}</b> left today ({solved}/{goal}).\n"
        f"{time_left_text(now_ist)} — keep your <b>{streak}-day</b> streak alive!",
    )


def final_call_message(
    handle: str | None,
    solved_today: int | None,
    daily_target: int | None,
    current_streak: int | None,
    now_ist: datetime | None,
    *,
    cf_unreachable: bool = False,
) -> str:
    """Urgent short final-call message before midnight IST."""
    safe_handle = html.escape(str(handle or "coder"))
    goal = max(1, _safe_int(daily_target, 1))
    solved = max(0, _safe_int(solved_today, 0))
    remaining = max(1, goal - solved)
    streak = max(0, _safe_int(current_streak, 0))
    prob_word = "problem" if remaining == 1 else "problems"
    if cf_unreachable:
        return _card(
            "🚨",
            "Final call!",
            f"Hey {safe_handle}, {CF_UNREACHABLE_NOTE}\n"
            f"Only <b>{time_left_text(now_ist)}</b> · streak: <b>{streak}-day</b>.",
        )
    return _card(
        "🚨",
        "Final call!",
        f"{safe_handle}, only <b>{time_left_text(now_ist)}</b>!\n"
        f"Solve <b>{remaining} {prob_word}</b> now to save your <b>{streak}-day</b> streak.",
    )


def done_message(
    chat_id: int,
    day: date,
    handle: str | None,
    current_streak: int | None,
    solved_today: int = 1,
    daily_target: int = 1,
) -> str:
    """Build one of 4 deterministic HTML completion confirmations."""
    safe_handle = html.escape(str(handle or "coder"))
    goal = max(1, _safe_int(daily_target, 1))
    solved = max(0, _safe_int(solved_today, 0))
    streak = max(0, _safe_int(current_streak, 0))
    bar = progress_bar(solved, goal)
    idx = _variant_index(chat_id, day, 4)

    bodies = (
        ("Done for today!", f"Great work, {safe_handle}. {bar}\nStreak: <b>{streak}</b> day(s) 🔥"),
        ("Target cleared!", f"Solid session, {safe_handle}. {bar}\nStreak: <b>{streak}</b> day(s) 🔥"),
        ("Goal complete!", f"Nice consistency, {safe_handle}. {bar}\nStreak: <b>{streak}</b> day(s) 🔥"),
        ("Day locked in!", f"Well solved, {safe_handle}. {bar}\nStreak: <b>{streak}</b> day(s) 🔥"),
    )
    title, body = bodies[idx]
    return _card("✅", title, body)


def missed_message(chat_id: int, missed_day: date, handle: str | None) -> str:
    """Build one of 4 deterministic HTML missed-day reset notices."""
    safe_handle = html.escape(str(handle or "coder"))
    day_str = missed_day.isoformat()
    idx = _variant_index(chat_id, missed_day, 4)

    bodies = (
        (f"Streak reset ({day_str})", f"Hey {safe_handle}, you missed {day_str} so your streak reset to 0.\nOne solve today starts it again!"),
        (f"Missed day ({day_str})", f"{safe_handle}, your goal was incomplete on {day_str} (streak reset to 0).\nBounce back with a solve today."),
        (f"Target missed ({day_str})", f"Streak reset to 0 after {day_str}, {safe_handle}.\nKnock out today's problem to begin day 1."),
        (f"Fresh start after {day_str}", f"No worries, {safe_handle} — missing {day_str} reset your streak to 0.\nSolve today's goal to kick off your next run."),
    )
    title, body = bodies[idx]
    return _card("💔", title, body)


def buddy_alert_message(handle: str | None, missed_day: date) -> str:
    safe_handle = html.escape(str(handle or "your friend"))
    return _card(
        "💔",
        "Buddy Alert",
        f"{safe_handle} missed their Codeforces goal on {missed_day.isoformat()}.\n"
        "Send them a quick nudge to help them bounce back today!",
    )


def milestone_message(streak: int, handle: str | None = None) -> str | None:
    if streak not in MILESTONES:
        return None
    blurb = _MILESTONE_BLURBS[streak]
    who = f"Congrats, {html.escape(handle)}! " if handle else ""
    return _card(
        "🏆",
        f"{streak}-Day Streak Milestone!",
        f"{who}You hit <b>{streak}</b> days in a row.\n{blurb}",
    )


def completion_milestone_for_user(streak: int, handle: str | None = None) -> str | None:
    return milestone_message(streak, handle)


def help_message() -> str:
    """Short friendly guide explaining what each button and command does."""
    return _card(
        "❓",
        "How GrindSolve Works",
        "• <b>🔥 My streak</b> — today's goal, milestone bar, and week strip\n"
        "• <b>🎯 Get a problem</b> — an unsolved problem matched to you\n"
        "• <b>🏆 Leaderboard</b> — top 10 streaks and your rank\n"
        "• <b>📅 Contests</b> — upcoming Codeforces rounds in IST\n"
        "• <b>⚙️ Settings</b> — reminders, goal, difficulty, rules, dashboard\n"
        "All times are in IST. Send /cancel anytime to stop setup.",
    )


def error_message(detail: str | None = None) -> str:
    """Friendly one-line error fallback."""
    if detail:
        return f"⚠️ {html.escape(detail)}"
    return "⚠️ Something went wrong, please try again."


def build_admin_status_card(status: dict[str, Any]) -> str:
    """Build clean HTML status card for the hidden admin-only /status command."""
    last_tick = html.escape(str(status.get("last_successful_tick_ist") or "Never"))
    mins_since = status.get("minutes_since_last_tick")
    mins_label = f"{mins_since}m ago" if isinstance(mins_since, int) else "n/a"
    active_users = _safe_int(status.get("active_users"), 0)
    cf_fails = _safe_int(status.get("consecutive_cf_failures"), 0)
    rollover_pending = _safe_int(status.get("rollover_pending_count"), 0)
    unreach_ist = status.get("cf_unreachable_since_ist")
    if status.get("cf_circuit_open"):
        cb_until = html.escape(str(status.get("cf_circuit_open_until_ist") or ""))
        cb_mins = _safe_int(status.get("cf_circuit_minutes_left"), 0)
        cb_line = f"<b>OPEN</b> until {cb_until} ({cb_mins}m left)"
    else:
        cb_line = "Closed"
    unreach_line = (
        f"\nCodeforces unreachable since {html.escape(str(unreach_ist))}"
        if unreach_ist
        else ""
    )
    last_type = status.get("last_alert_type")
    last_at = status.get("last_alert_ist") or "None"
    alert_line = (
        f"<b>{html.escape(str(last_type))}</b> ({html.escape(str(last_at))})"
        if last_type
        else "None"
    )
    body = (
        f"Last tick: <b>{last_tick}</b> ({mins_label})\n"
        f"Active users: <b>{active_users}</b>\n"
        f"CF failures in a row: <b>{cf_fails}</b>\n"
        f"CF circuit breaker: {cb_line}{unreach_line}\n"
        f"Rollover pending: <b>{rollover_pending}</b>\n"
        f"Last alert: {alert_line}"
    )
    return _card("🩺", "System Status", body)


def recommend_problem_message(
    problem: dict[str, object],
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    widened_from: str | None = None,
) -> str:
    """Compact recommendation card with escaped name and tag chips (URL lives on button)."""
    safe_name = html.escape(str(problem.get("name") or "Problem"))
    raw_tags = problem.get("tags") or []
    tag_chips = [
        f"<code>{html.escape(str(t))}</code>"
        for t in (raw_tags if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes)) else [])
    ]
    tags_line = " · ".join(tag_chips[:5]) if tag_chips else "none"
    rating = problem.get("rating")
    rating_str = str(rating) if rating is not None else "unrated"
    safe_range = html.escape(range_label or "Auto")
    range_note = " (widened ±200)" if widened_from else ""

    lines = [
        f"Rating: <b>{rating_str}</b>  ·  Range: {safe_range}{range_note}",
    ]
    if active_tag:
        lines.append(f"Filter: <code>{html.escape(active_tag)}</code>")
    lines.append(f"Tags: {tags_line}")
    return _card("🎯", safe_name, "\n".join(lines))


def no_recommend_message(
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    already_widened: bool = False,
) -> str:
    safe_range = html.escape(range_label or "Auto")
    if range_label == "Auto":
        body = "No matching unsolved problem right now. Try a different tag or adjust your range."
    elif active_tag:
        safe_tag = html.escape(active_tag)
        extra = " (even after widening by 200)" if already_widened else ""
        body = f"No unsolved problems for <code>{safe_tag}</code> in {safe_range}{extra}."
    else:
        extra = " (even after widening by 200)" if already_widened else ""
        body = f"No unsolved problems in {safe_range}{extra}."
    return _card("🎯", "No Match Found", body)


# ---------------------------------------------------------------------------
# Keyboard & full screen builders returning (html_text, InlineKeyboardMarkup)
# ---------------------------------------------------------------------------

def build_reminder_reply_markup_dict() -> dict[str, Any]:
    """Plain JSON inline keyboard dict for telegram_send.send_message."""
    return {
        "inline_keyboard": [
            [{"text": "✅ I solved it, check now", "callback_data": "chk:now"}],
            [{"text": "🎯 Give me a problem", "callback_data": "rec:more"}],
        ]
    }


def build_reminder_markup() -> InlineKeyboardMarkup:
    """PTB InlineKeyboardMarkup matching reminder & final-call quick-action buttons."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ I solved it, check now", callback_data="chk:now")],
            [InlineKeyboardButton("🎯 Give me a problem", callback_data="rec:more")],
        ]
    )


def build_welcome_new_screen() -> tuple[str, InlineKeyboardMarkup]:
    """Onboarding welcome screen for brand-new unregistered users (no buddy)."""
    return (
        welcome_message(),
        InlineKeyboardMarkup([[InlineKeyboardButton("Let's go", callback_data="ob:go")]]),
    )


def build_unregistered_screen() -> tuple[str, InlineKeyboardMarkup]:
    """Friendly nudge asking an unregistered user to start setup."""
    return (
        _card(
            "👋",
            "Quick Setup Needed",
            "You're not set up yet — it takes under a minute to link your Codeforces account.",
        ),
        InlineKeyboardMarkup([[InlineKeyboardButton("Let's go", callback_data="ob:go")]]),
    )


def build_onboarding_ask_handle_screen(
    prompt_text: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    text = prompt_text if prompt_text is not None else onboarding_ask_handle_message()
    return (
        text,
        InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="ob:cancel")]]),
    )


def build_onboarding_confirm_screen(
    handle: str, rating: int | None
) -> tuple[str, InlineKeyboardMarkup]:
    return (
        onboarding_confirm_handle_message(handle, rating),
        InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Yes, that's me", callback_data="ob:yes"),
                    InlineKeyboardButton("No, retype", callback_data="ob:retype"),
                ]
            ]
        ),
    )


def build_onboarding_choice_screen() -> tuple[str, InlineKeyboardMarkup]:
    return (
        onboarding_setup_choice_message(),
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("⚡ Use defaults (recommended)", callback_data="ob:def")],
                [InlineKeyboardButton("🛠 Quick setup", callback_data="ob:qs")],
            ]
        ),
    )


def build_onboarding_q1_screen(selected: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    buttons = [
        InlineKeyboardButton(f"✅ {n}" if selected == n else str(n), callback_data=f"ob:q1:{n}")
        for n in Q1_OPTIONS
    ]
    return (
        "How many problems a day?",
        InlineKeyboardMarkup([buttons, [InlineKeyboardButton("⬅️ Back", callback_data="ob:q1:back")]]),
    )


def build_onboarding_q2_screen(selected: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    buttons = [
        InlineKeyboardButton(
            f"✅ {label}" if selected == mins else label,
            callback_data=f"ob:q2:{mins}",
        )
        for mins, label in Q2_OPTIONS
    ]
    return (
        "When should I start reminding you? (IST)",
        InlineKeyboardMarkup([buttons, [InlineKeyboardButton("⬅️ Back", callback_data="ob:q2:back")]]),
    )


def build_onboarding_q3_screen(selected: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    buttons = [
        InlineKeyboardButton(
            f"✅ {label}" if selected == mins else label,
            callback_data=f"ob:q3:{mins}",
        )
        for mins, label in Q3_OPTIONS
    ]
    return (
        "When is your final call? (IST)",
        InlineKeyboardMarkup([buttons, [InlineKeyboardButton("⬅️ Back", callback_data="ob:q3:back")]]),
    )


def build_onboarding_all_set_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """3-line 'You're all set' screen with no buddy option."""
    target = 1 if user.daily_target is None else int(user.daily_target)
    start_min = 1080 if user.reminder_start_minute is None else int(user.reminder_start_minute)
    final_min = 1320 if user.final_call_minute is None else int(user.final_call_minute)
    min_rating = 800 if user.min_rating is None else int(user.min_rating)
    text = onboarding_all_set_message(
        user.cf_handle or "coder",
        target,
        start_min,
        final_min,
        min_rating,
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Get a problem now", callback_data="m:rec")],
            [
                InlineKeyboardButton("Change setup", callback_data="ob:change"),
                InlineKeyboardButton("Open menu", callback_data="m:home"),
            ],
        ]
    )
    return text, keyboard


def build_error_screen(back_callback: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Friendly one-line error screen with Home (and optional Back) button."""
    return error_message(), InlineKeyboardMarkup([_nav_row(back_callback, include_home=True)])


def build_action_result(
    text: str,
    *,
    back_callback: str | None = "m:home",
    back_label: str = "⬅️ Back",
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
    is_html: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = list(extra_rows or [])
    if back_callback == "m:home":
        rows.append([InlineKeyboardButton("🏠 Home", callback_data="m:home")])
    elif back_callback:
        rows.append(
            [
                InlineKeyboardButton(back_label, callback_data=back_callback),
                InlineKeyboardButton("🏠 Home", callback_data="m:home"),
            ]
        )
    else:
        rows.append([InlineKeyboardButton("🏠 Home", callback_data="m:home")])
    rendered = text if is_html else html.escape(text)
    return rendered, InlineKeyboardMarkup(rows)


def build_main_menu(
    user: User,
    *,
    solved_today: int = 0,
    today_status: str = "PENDING",
    public_url: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Main Menu: short greeting, today's status, and crisp 2-column button grid."""
    safe_handle = html.escape(str(user.cf_handle or "coder"))
    goal = max(1, _safe_int(user.daily_target, 1))
    solved = max(0, _safe_int(solved_today, 0))
    cur = max(0, _safe_int(user.current_streak, 0))
    best = max(cur, _safe_int(user.longest_streak, 0))
    is_done = (today_status or "") == "COMPLETED"
    today_line = "Today: ✅ done" if is_done else f"Today: ⏳ not solved yet ({solved}/{goal})"

    text = _card(
        "👋",
        f"Hi, {safe_handle}",
        f"{today_line}\n🔥 Streak: <b>{cur}</b> day(s)  ·  Best: <b>{best}</b>",
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔥 My streak", callback_data="m:streak"),
                InlineKeyboardButton("🎯 Get a problem", callback_data="m:rec"),
            ],
            [
                InlineKeyboardButton("🏆 Leaderboard", callback_data="m:lb"),
                InlineKeyboardButton("📅 Contests", callback_data="m:contests"),
            ],
            [
                InlineKeyboardButton("⚙️ Settings", callback_data="s:home"),
                InlineKeyboardButton("❓ Help", callback_data="m:help"),
            ],
        ]
    )
    return text, keyboard


def build_streak_card_markup() -> InlineKeyboardMarkup:
    """Buttons for the Streak Card: Get a problem, Refresh, Home."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎯 Get a problem", callback_data="m:rec"),
                InlineKeyboardButton("🔄 Refresh", callback_data="m:streak"),
            ],
            [InlineKeyboardButton("🏠 Home", callback_data="m:home")],
        ]
    )


def build_leaderboard_message(data: dict[str, Any]) -> str:
    """Render top 10 leaderboard with medals and requesting user highlighted ('👉 You')."""
    rows = data.get("top") or []
    me = data.get("me")
    total = _safe_int(data.get("total"), 0)

    if total == 0 or not rows:
        return _card("🏆", "Leaderboard", "No active users on the board yet.")

    medals = {1: "🥇 ", 2: "🥈 ", 3: "🥉 "}
    me_rank = me.get("rank") if isinstance(me, dict) else None
    lines: list[str] = []

    for row in rows:
        rank = _safe_int(row.get("rank"), 0)
        prefix = medals.get(rank, f"{rank}. ")
        done_icon = "✅" if row.get("done_today") else "⏳"
        safe_handle = html.escape(str(row.get("cf_handle") or "coder"))
        streak = max(0, _safe_int(row.get("current_streak"), 0))
        you_tag = "  <b>👉 You</b>" if (me_rank is not None and rank == me_rank) else ""
        lines.append(f"{prefix}{safe_handle} — <b>{streak}d</b> {done_icon}{you_tag}")

    if total == 1:
        lines.append("")
        lines.append("You're the only one here so far — share the bot with friends!")
    elif isinstance(me, dict) and _safe_int(me.get("rank"), 0) > 10:
        me_streak = max(0, _safe_int(me.get("current_streak"), 0))
        lines.append("")
        lines.append(f"<b>👉 You:</b> #{me['rank']} of {total} — <b>{me_streak}d</b>")

    return _card("🏆", "Leaderboard", "\n".join(lines))


def build_leaderboard_markup() -> InlineKeyboardMarkup:
    """Buttons for the Leaderboard screen: Refresh, Home."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="m:lb"),
                InlineKeyboardButton("🏠 Home", callback_data="m:home"),
            ]
        ]
    )


def build_contests_screen(
    contests: list[dict[str, Any]],
    *,
    title_label: str = "Upcoming Contests",
    empty_hint: str | None = None,
    include_nav: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    """Clean one-line-per-contest list with IST start time, length, and link buttons."""
    if not contests:
        body = empty_hint or "No matching contests scheduled right now."
        rows = [[InlineKeyboardButton("🔄 Refresh", callback_data="m:contests"), InlineKeyboardButton("🏠 Home", callback_data="m:home")]] if include_nav else []
        return _card("📅", title_label, body), InlineKeyboardMarkup(rows)

    lines: list[str] = []
    btn_rows: list[list[InlineKeyboardButton]] = []
    for c in contests[:5]:
        name = str(c.get("name") or "Contest")
        short_name = name if len(name) <= 28 else name[:25] + "..."
        start_dt = c.get("start")
        start_str = (
            _to_ist(start_dt).strftime("%d %b, %I:%M %p").replace(" 0", " ") + " IST"
            if isinstance(start_dt, datetime)
            else "TBA"
        )
        dur_mins = _safe_int(c.get("duration_minutes"), 0)
        hours, mins = divmod(max(0, dur_mins), 60)
        dur_str = f"{hours}h {mins}m" if (hours and mins) else (f"{hours}h" if hours else f"{mins}m")
        lines.append(f"• <b>{html.escape(name)}</b> — {start_str} ({dur_str})")
        cid = c.get("id")
        if cid is not None:
            btn_rows.append(
                [
                    InlineKeyboardButton(
                        f"🔗 {short_name}",
                        url=f"https://codeforces.com/contest/{cid}",
                    )
                ]
            )

    if include_nav:
        btn_rows.append(
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="m:contests"),
                InlineKeyboardButton("🏠 Home", callback_data="m:home"),
            ]
        )
    return _card("📅", title_label, "\n".join(lines)), InlineKeyboardMarkup(btn_rows)


def build_help_screen() -> tuple[str, InlineKeyboardMarkup]:
    """Help screen with Back and Home buttons."""
    return help_message(), InlineKeyboardMarkup([_nav_row("m:home", include_home=True)])


def _dashboard_url_for_user(user: User, public_url: str) -> str | None:
    cleaned = (public_url or "").strip().rstrip("/")
    if cleaned.startswith("https://") and user.cf_handle:
        return f"{cleaned}/?h={quote(user.cf_handle, safe='')}"
    return None


def build_dashboard_screen(user: User, public_url: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Sub-screen showing the user's personal stats dashboard link."""
    url = _dashboard_url_for_user(user, public_url)
    rows: list[list[InlineKeyboardButton]] = []
    if url:
        body = "Open your personal solve calendar, rating breakdown, and recent solves."
        rows.append([InlineKeyboardButton("📊 Open dashboard", url=url)])
    else:
        body = "The web dashboard link isn't configured yet."
    rows.append(_nav_row("s:home", include_home=True))
    return _card("📊", "Dashboard", body), InlineKeyboardMarkup(rows)


def build_settings_home(user: User, *, public_url: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Settings Home grouped cleanly with one button per section and plain-word values."""
    s = get_settings(user)
    target = max(1, _safe_int(user.daily_target, 1))
    rating_val = 800 if user.min_rating is None else _safe_int(user.min_rating, 800)
    min_rating = "any rating" if rating_val == 0 else f"{rating_val}+"
    rem_state = "ON" if s["reminders_enabled"] else "OFF"
    rem_start = format_ist_time(s["reminder_start_minute"], 1080)
    rem_interval = describe_interval(s["reminder_interval_minutes"])
    fc_state = "ON" if s["final_call_enabled"] else "OFF"
    fc_time = format_ist_time(s["final_call_minute"], 1320)
    ca_state = "ON" if s["contest_alerts_enabled"] else "OFF"
    ca_divs = html.escape(format_contest_divs(s["contest_divs"]))
    repeats = "ON" if user.count_repeats else "OFF"
    attempts = "ON" if user.count_attempts else "OFF"
    rec_range = html.escape(describe_recommend_range(user))

    body = (
        f"⏰ Reminders: <b>{rem_state}</b> ({rem_start}, {rem_interval}) · Final {fc_state} ({fc_time})\n"
        f"🎯 Goal: <b>{target}/day</b> · Difficulty: <b>{min_rating}</b>\n"
        f"📅 Contests: <b>{ca_state}</b> ({ca_divs})\n"
        f"🧮 Rules: repeats {repeats} · attempts {attempts}\n"
        f"💡 Recommendations: <b>{rec_range}</b>"
    )

    dash_url = _dashboard_url_for_user(user, public_url)
    dash_btn = (
        InlineKeyboardButton("📊 Dashboard link", url=dash_url)
        if dash_url
        else InlineKeyboardButton("📊 Dashboard link", callback_data="s:dash")
    )

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⏰ Reminders", callback_data="rem:v")],
            [InlineKeyboardButton("🎯 Daily goal and difficulty", callback_data="goal:v")],
            [InlineKeyboardButton("📅 Contest alerts", callback_data="con:v")],
            [InlineKeyboardButton("🧮 Streak rules", callback_data="rule:v")],
            [InlineKeyboardButton("💡 Recommendation range", callback_data="rr:v")],
            [dash_btn],
            _nav_row("m:home", include_home=True),
        ]
    )
    return _card("⚙️", "Settings", body), keyboard


def build_reminders_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    s = get_settings(user)
    start_str = format_ist_time(s["reminder_start_minute"], 1080)
    fc_str = format_ist_time(s["final_call_minute"], 1320)
    interval_desc = describe_interval(s["reminder_interval_minutes"])
    rem_badge = "🔔 Reminders: ON" if s["reminders_enabled"] else "🔕 Reminders: OFF"
    fc_badge = "🚨 Final call: ON" if s["final_call_enabled"] else "🚨 Final call: OFF"

    body = (
        f"Reminders: <b>{'ON' if s['reminders_enabled'] else 'OFF'}</b> · Starts <b>{start_str} IST</b>\n"
        f"Frequency: <b>{interval_desc}</b>\n"
        f"Final call: <b>{'ON' if s['final_call_enabled'] else 'OFF'}</b> · <b>{fc_str} IST</b>\n"
        "<i>Your day always ends at midnight IST.</i>"
    )

    freq_row = [
        InlineKeyboardButton(
            f"✅ {label}" if s["reminder_interval_minutes"] == mins else label,
            callback_data=f"rem:int:{mins}",
        )
        for mins, label in INTERVAL_CHIPS
    ]

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(rem_badge, callback_data="rem:tgl")],
            [
                InlineKeyboardButton("−30m", callback_data="rem:st:-"),
                InlineKeyboardButton(f"⏰ {start_str}", callback_data="rem:noop"),
                InlineKeyboardButton("+30m", callback_data="rem:st:+"),
            ],
            freq_row,
            [InlineKeyboardButton(fc_badge, callback_data="fin:tgl")],
            [
                InlineKeyboardButton("−30m", callback_data="fin:t:-"),
                InlineKeyboardButton(f"🚨 {fc_str}", callback_data="rem:noop"),
                InlineKeyboardButton("+30m", callback_data="fin:t:+"),
            ],
            _nav_row("s:home", include_home=True),
        ]
    )
    return _card("⏰", "Reminders", body), keyboard


def build_daily_goal_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    target = max(1, _safe_int(user.daily_target, 1))
    rating_val = 800 if user.min_rating is None else _safe_int(user.min_rating, 800)
    min_label = "None (0)" if rating_val == 0 else f"{rating_val}+"
    body = (
        f"Daily target: <b>{target}</b> problem(s) per day (1–10)\n"
        f"Minimum rating: <b>{min_label}</b> (0 = no minimum, or 800–3500)"
    )

    preset_buttons = [
        InlineKeyboardButton(
            ("✅ " if rating_val == val else "") + ("None" if val == 0 else str(val)),
            callback_data=f"goal:mr:{val}",
        )
        for val in RATING_PRESETS
    ]

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("−", callback_data="goal:t:-"),
                InlineKeyboardButton(f"🎯 Target: {target}", callback_data="goal:noop"),
                InlineKeyboardButton("+", callback_data="goal:t:+"),
            ],
            preset_buttons[:4],
            preset_buttons[4:],
            [
                InlineKeyboardButton("−100", callback_data="goal:mr:-"),
                InlineKeyboardButton(f"📊 Min: {min_label}", callback_data="goal:noop"),
                InlineKeyboardButton("+100", callback_data="goal:mr:+"),
            ],
            _nav_row("s:home", include_home=True),
        ]
    )
    return _card("🎯", "Daily Goal & Difficulty", body), keyboard


def build_contest_alerts_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    s = get_settings(user)
    selected_divs = set(s["contest_divs"])
    ca_badge = "🔔 Contest alerts: ON" if s["contest_alerts_enabled"] else "🔕 Contest alerts: OFF"
    timings = " &amp; ".join(
        p
        for p, enabled in (
            ("1 day before", s["contest_alert_day"]),
            ("1 hour before", s["contest_alert_hour"]),
        )
        if enabled
    ) or "none"

    body = (
        f"Alerts: <b>{'ON' if s['contest_alerts_enabled'] else 'OFF'}</b>\n"
        f"Divisions: <b>{html.escape(format_contest_divs(s['contest_divs']))}</b>\n"
        f"Timing: <b>{timings}</b>"
    )

    div_buttons = [
        InlineKeyboardButton(
            ("✅ " if tok in selected_divs else "⬜ ") + CONTEST_DIV_CHIPS[tok],
            callback_data=f"con:div:{tok}",
        )
        for tok in ALLOWED_DIVS
    ]

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(ca_badge, callback_data="con:tgl")],
            div_buttons[:3],
            div_buttons[3:],
            [
                InlineKeyboardButton(
                    ("✅ " if s["contest_alert_day"] else "⬜ ") + "1 day before",
                    callback_data="con:tm:day",
                ),
                InlineKeyboardButton(
                    ("✅ " if s["contest_alert_hour"] else "⬜ ") + "1 hour before",
                    callback_data="con:tm:hour",
                ),
            ],
            _nav_row("s:home", include_home=True),
        ]
    )
    return _card("📅", "Contest Alerts", body), keyboard


def build_streak_rules_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    rep_state = "ON" if user.count_repeats else "OFF"
    att_state = "ON" if user.count_attempts else "OFF"
    body = (
        f"Repeats (<b>{rep_state}</b>): re-solving older problems counts.\n"
        f"Attempts (<b>{att_state}</b>): wrong submissions also count.\n"
        "<i>Both OFF is the strict default.</i>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"🔁 Count repeats: {rep_state}", callback_data="rule:rep")],
            [InlineKeyboardButton(f"🧪 Count attempts: {att_state}", callback_data="rule:att")],
            _nav_row("s:home", include_home=True),
        ]
    )
    return _card("🧮", "Streak Rules", body), keyboard


def build_buddy_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    buddy_label = (
        f"<code>{user.buddy_chat_id}</code>"
        if user.buddy_chat_id is not None
        else "not set"
    )
    body = (
        f"Current buddy: {buddy_label}\n"
        "Your buddy gets a message if you miss your daily goal."
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🔗 Create invite link", callback_data="bud:inv")]
    ]
    if user.buddy_chat_id is not None:
        rows.append([InlineKeyboardButton("❌ Remove buddy", callback_data="bud:off")])
    rows.append(_nav_row("s:home", include_home=True))
    return _card("👥", "Accountability Buddy", body), InlineKeyboardMarkup(rows)


def build_buddy_invite_link_screen(invite_url: str) -> tuple[str, InlineKeyboardMarkup]:
    safe_url = html.escape(invite_url)
    body = (
        "Send this link to your friend. When they open it and tap <b>Accept</b>, "
        "they'll be linked as your buddy:\n"
        f"{safe_url}"
    )
    return _card("🔗", "Buddy Invite Link", body), InlineKeyboardMarkup([_nav_row("bud:v", include_home=True)])


def build_buddy_remove_confirm_screen(buddy_chat_id: int | None) -> tuple[str, InlineKeyboardMarkup]:
    buddy_str = f"<code>{buddy_chat_id}</code>" if buddy_chat_id is not None else "your buddy"
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Yes, remove", callback_data="bud:off:y"),
                InlineKeyboardButton("Cancel", callback_data="bud:v"),
            ],
            _nav_row("bud:v", include_home=True),
        ]
    )
    return _card("👥", "Remove Buddy?", f"Remove {buddy_str} as your accountability buddy?"), keyboard


def build_buddy_request_screen(
    inviter_handle: str, inviter_chat_id: int
) -> tuple[str, InlineKeyboardMarkup]:
    safe_handle = html.escape(str(inviter_handle or "A friend"))
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Accept", callback_data=f"bud:ok:{inviter_chat_id}"),
                InlineKeyboardButton("❌ Decline", callback_data="bud:no"),
            ]
        ]
    )
    return (
        _card(
            "👥",
            "Buddy Request",
            f"<b>{safe_handle}</b> wants you as their accountability buddy.\n"
            "You'll get a message if they miss a day.",
        ),
        keyboard,
    )


def _format_rec_callback(
    action: str,
    tag: str | None = None,
    rating_range: tuple[int, int] | None = None,
) -> tuple[str, bool]:
    range_part = (
        f"{int(rating_range[0])}-{int(rating_range[1])}" if rating_range is not None else ""
    )
    clean_tag = tag.strip() if tag and tag.strip() else ""

    if clean_tag and range_part:
        candidate = f"rec:{action}:{clean_tag}:{range_part}"
    elif clean_tag:
        candidate = f"rec:{action}:{clean_tag}"
    elif range_part:
        candidate = f"rec:{action}::{range_part}"
    else:
        candidate = f"rec:{action}"

    if len(candidate.encode("utf-8")) <= 64:
        return candidate, False

    fallback = f"rec:{action}::{range_part}" if range_part else f"rec:{action}"
    return fallback, True


def build_recommend_range_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    is_auto = user.recommend_min is None or user.recommend_max is None
    eff_min, eff_max = effective_recommend_bounds(user)
    mode_desc = (
        f"Auto ({eff_min}–{eff_max}, widens up to 3500)"
        if is_auto
        else f"Custom ({eff_min}–{eff_max}, strict)"
    )
    body = (
        f"Current mode: <b>{html.escape(mode_desc)}</b>\n"
        "<i>Separate from your streak minimum rating.</i>"
    )

    auto_btn = InlineKeyboardButton("🎯 Auto ✅" if is_auto else "🎯 Auto", callback_data="rr:auto")
    preset_buttons = [
        InlineKeyboardButton(
            f"✅ {lo}-{hi}" if (not is_auto and eff_min == lo and eff_max == hi) else f"{lo}-{hi}",
            callback_data=f"rr:p:{lo}-{hi}",
        )
        for lo, hi in RECOMMEND_PRESETS
    ]
    preset_rows = [preset_buttons[i : i + 3] for i in range(0, len(preset_buttons), 3)]

    rows: list[list[InlineKeyboardButton]] = [
        [auto_btn],
        *preset_rows,
        [
            InlineKeyboardButton(f"Min: {eff_min}", callback_data="rr:noop"),
            InlineKeyboardButton("−100", callback_data="rr:min:-"),
            InlineKeyboardButton("+100", callback_data="rr:min:+"),
        ],
        [
            InlineKeyboardButton(f"Max: {eff_max}", callback_data="rr:noop"),
            InlineKeyboardButton("−100", callback_data="rr:max:-"),
            InlineKeyboardButton("+100", callback_data="rr:max:+"),
        ],
        _nav_row("s:home", include_home=True),
    ]
    return _card("💡", "Recommendation Range", body), InlineKeyboardMarkup(rows)


def build_recommend_problem_screen(
    problem: dict[str, Any],
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    one_off_range: tuple[int, int] | None = None,
    widened_from: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    text = recommend_problem_message(
        problem,
        active_tag=active_tag,
        range_label=range_label,
        widened_from=widened_from,
    )
    more_cb, _ = _format_rec_callback("more", active_tag, one_off_range)
    pick_tag_cb, _ = _format_rec_callback("tag", None, one_off_range)
    contest_id = problem.get("contest_id")
    index = problem.get("index")
    rows: list[list[InlineKeyboardButton]] = []
    if contest_id is not None and index is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    "🔗 Open on Codeforces",
                    url=f"https://codeforces.com/problemset/problem/{contest_id}/{index}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("🔀 Another one", callback_data=more_cb),
            InlineKeyboardButton("🏷 Tag", callback_data=pick_tag_cb),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🎚 Range", callback_data="rr:v"),
            InlineKeyboardButton("🏠 Home", callback_data="m:home"),
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def build_recommend_empty_screen(
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    widen_range: tuple[int, int] | None = None,
    already_widened: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    text = no_recommend_message(
        active_tag=active_tag,
        range_label=range_label,
        already_widened=already_widened,
    )
    is_custom = widen_range is not None and range_label != "Auto"
    if is_custom and not already_widened:
        widen_cb, _ = _format_rec_callback("widen", active_tag, widen_range)
        rows = [
            [InlineKeyboardButton("↔ Widen by 200", callback_data=widen_cb)],
            [
                InlineKeyboardButton("🎚 Range", callback_data="rr:v"),
                InlineKeyboardButton("🏠 Home", callback_data="m:home"),
            ],
        ]
    else:
        pick_tag_cb, _ = _format_rec_callback("tag", None, widen_range if is_custom else None)
        rows = [
            [
                InlineKeyboardButton("🏷 Tag", callback_data=pick_tag_cb),
                InlineKeyboardButton("🎚 Range", callback_data="rr:v"),
            ],
            _nav_row("m:home", include_home=True),
        ]
    return text, InlineKeyboardMarkup(rows)


def build_recommend_tags_screen(
    tags: list[str],
    *,
    one_off_range: tuple[int, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    safe_buttons: list[InlineKeyboardButton] = []
    for raw_tag in tags:
        cb, dropped = _format_rec_callback("tag", raw_tag, one_off_range)
        if dropped:
            continue
        safe_buttons.append(InlineKeyboardButton(raw_tag, callback_data=cb))
        if len(safe_buttons) >= 12:
            break

    rows: list[list[InlineKeyboardButton]] = [
        safe_buttons[i : i + 3] for i in range(0, len(safe_buttons), 3)
    ]
    rows.append(_nav_row("m:rec", include_home=True))

    range_note = f" ({one_off_range[0]}–{one_off_range[1]})" if one_off_range is not None else ""
    body = "Choose a tag below:" if safe_buttons else "No tags available yet."
    return _card("🏷", f"Pick a Tag{html.escape(range_note)}", body), InlineKeyboardMarkup(rows)
