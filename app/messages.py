"""Pure HTML message builders, progress visualizations, and milestone copy."""

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
import hashlib
import html

from app.timeutils import IST
from app.user_settings import format_minute_short

MAX_MESSAGE_LENGTH = 4000
MILESTONES: list[int] = [7, 14, 30, 50, 100, 200, 365]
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


def _to_ist(dt: datetime) -> datetime:
    """Ensure a datetime is timezone-aware in IST."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _clamp_message(text: str, limit: int = MAX_MESSAGE_LENGTH - 1) -> str:
    """Keep outgoing HTML messages strictly under Telegram's 4000-char safety budget."""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _variant_index(chat_id: int, day: date, count: int = 4) -> int:
    """Choose a deterministic message variant index in [0, count) from (chat_id, day)."""
    digest = hashlib.sha256(f"{chat_id}:{day.isoformat()}".encode("utf-8")).digest()
    return digest[0] % count


def progress_bar(done: int, target: int, width: int = 10) -> str:
    """Render a fixed-width progress bar string such as '▰▰▰▱▱▱▱▱▱▱ 1/3'."""
    safe_done = max(0, int(done))
    safe_target = max(0, int(target))
    safe_width = max(1, int(width))

    if safe_target == 0:
        filled = safe_width if safe_done > 0 else 0
    elif safe_done >= safe_target:
        filled = safe_width
    else:
        filled = min(safe_width, max(0, (safe_done * safe_width) // safe_target))

    bar = "▰" * filled + "▱" * (safe_width - filled)
    return f"{bar} {safe_done}/{safe_target}"


def week_strip(statuses: Sequence[str | None], *, today: date | None = None) -> str:
    """Render 7-day status emoji strip oldest->today with weekday initials on the line above."""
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


def time_left_text(now_ist: datetime) -> str:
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


def streak_message(
    handle: str,
    current_streak: int,
    longest_streak: int,
    solved_today: int,
    daily_target: int,
    today_status: str,
    week_statuses: Sequence[str | None],
    now_ist: datetime,
    *,
    warning: str | None = None,
) -> str:
    """Build the formatted HTML /streak and Streak button summary."""
    safe_handle = html.escape(handle or "coder")
    safe_status = html.escape(today_status)
    goal = max(1, int(daily_target))
    bar = progress_bar(solved_today, goal)
    strip = week_strip(week_statuses, today=_to_ist(now_ist).date())

    lines = [
        f"🔥 <b>{safe_handle}'s Streak</b>",
        f"Current streak: <b>{current_streak}</b> day(s) 🔥",
        f"Longest streak: <b>{longest_streak}</b> day(s)",
        f"Today ({safe_status}): {bar} ({max(0, solved_today)} of {goal})",
        strip,
        time_left_text(now_ist).capitalize() + ".",
    ]
    if warning:
        lines.append(f"⚠️ {html.escape(warning)}")
    return _clamp_message("\n".join(lines))


def reminder_message(
    handle: str,
    solved_today: int,
    daily_target: int,
    current_streak: int,
    now_ist: datetime,
) -> str:
    """Build an HTML daily reminder message with progress bar and time remaining."""
    safe_handle = html.escape(handle or "coder")
    goal = max(1, int(daily_target))
    bar = progress_bar(solved_today, goal)
    return _clamp_message(
        f"⏰ <b>Daily Reminder for {safe_handle}</b>\n"
        f"Progress: {bar} ({max(0, solved_today)} of {goal} today)\n"
        f"Your <b>{current_streak}</b>-day streak is waiting — {time_left_text(now_ist)}. 🔥"
    )


def final_call_message(
    handle: str,
    solved_today: int,
    daily_target: int,
    current_streak: int,
    now_ist: datetime,
) -> str:
    """Build an HTML final-call urgency message before midnight IST."""
    safe_handle = html.escape(handle or "coder")
    goal = max(1, int(daily_target))
    solved = max(0, int(solved_today))
    remaining = max(1, goal - solved)
    bar = progress_bar(solved, goal)
    return _clamp_message(
        f"🚨 <b>Final Call for {safe_handle}!</b>\n"
        f"Progress: {bar} ({solved} of {goal} today)\n"
        f"Only <b>{time_left_text(now_ist)}</b>! Solve {remaining} more to protect your {current_streak}-day streak. 🔥"
    )


def done_message(
    chat_id: int,
    day: date,
    handle: str,
    current_streak: int,
    solved_today: int = 1,
    daily_target: int = 1,
) -> str:
    """Build one of 4 deterministic encouraging HTML completion messages."""
    safe_handle = html.escape(handle or "coder")
    goal = max(1, int(daily_target))
    bar = progress_bar(solved_today, goal)
    idx = _variant_index(chat_id, day, 4)

    bodies = (
        f"✅ <b>Done for today!</b>\n"
        f"Great work, {safe_handle}. Today's goal is complete: {bar}\n"
        f"Streak: <b>{current_streak}</b> day(s) 🔥",
        f"✅ <b>Target cleared!</b>\n"
        f"Solid session, {safe_handle} — you finished {bar}.\n"
        f"Streak moves to <b>{current_streak}</b> day(s) 🔥",
        f"✅ <b>Goal complete for today!</b>\n"
        f"Way to stay consistent, {safe_handle}: {bar}\n"
        f"Current streak: <b>{current_streak}</b> day(s) 🔥",
        f"✅ <b>Day locked in!</b>\n"
        f"Nice solves, {safe_handle} ({bar}).\n"
        f"Streak is now <b>{current_streak}</b> day(s) 🔥",
    )
    return _clamp_message(bodies[idx])


def missed_message(chat_id: int, missed_day: date, handle: str) -> str:
    """Build one of 4 deterministic HTML missed-day reset messages."""
    safe_handle = html.escape(handle or "coder")
    day_str = missed_day.isoformat()
    idx = _variant_index(chat_id, missed_day, 4)

    bodies = (
        f"💔 <b>Streak reset on {day_str}</b>\n"
        f"Hey {safe_handle}, you missed your daily target on {day_str}, so your streak reset to 0.\n"
        "Fresh start today — one solve gets you moving again.",
        f"💔 <b>Missed day ({day_str})</b>\n"
        f"{safe_handle}, your Codeforces goal was incomplete on {day_str} and your streak reset to 0.\n"
        "Start a brand new streak today!",
        f"💔 <b>Target missed on {day_str}</b>\n"
        f"Your streak reset to 0 after {day_str}, {safe_handle}.\n"
        "Shake it off and solve today's problem to begin day 1.",
        f"💔 <b>Streak ended on {day_str}</b>\n"
        f"No worries, {safe_handle} — missing {day_str} reset your streak to 0.\n"
        "Knock out today's goal to kick off your next run.",
    )
    return _clamp_message(bodies[idx])


def buddy_alert_message(handle: str, missed_day: date) -> str:
    """Build an HTML buddy notification when a friend misses their goal."""
    safe_handle = html.escape(handle or "your friend")
    return _clamp_message(
        "💔 <b>Buddy Alert</b>\n"
        f"{safe_handle} missed their Codeforces goal on {missed_day.isoformat()}.\n"
        "Send them a nudge to help them bounce back today!"
    )


def milestone_message(streak: int, handle: str | None = None) -> str | None:
    """Return celebratory HTML milestone text when streak is in MILESTONES, else None."""
    if streak not in MILESTONES:
        return None
    blurb = _MILESTONE_BLURBS[streak]
    who = f"Congrats, {html.escape(handle)}! " if handle else ""
    return _clamp_message(
        f"🏆 <b>{streak}-Day Streak Milestone!</b>\n"
        f"{who}You hit <b>{streak}</b> days in a row. 🔥\n"
        f"{blurb}"
    )


def completion_milestone_for_user(streak: int, handle: str | None = None) -> str | None:
    """Return celebratory milestone HTML message only when streak hits a milestone."""
    return milestone_message(streak, handle)


def welcome_message() -> str:
    """Build the short 3-line welcome for a brand new unregistered user."""
    return _clamp_message(
        "Welcome to GrindSolve! I help you build a daily Codeforces streak.\n"
        "I check your Codeforces solves automatically and remind you before midnight IST.\n"
        "Setup takes under a minute."
    )


def onboarding_ask_handle_message() -> str:
    """Prompt the user to type their Codeforces username."""
    return "What's your Codeforces username? Just type it."


def onboarding_confirm_handle_message(handle: str, rating: int | None) -> str:
    """Build the HTML handle confirmation prompt with escaped handle and rating."""
    safe_handle = html.escape(handle)
    rating_label = str(rating) if isinstance(rating, int) and not isinstance(rating, bool) else "unrated"
    return _clamp_message(f"Found: <b>{safe_handle}</b> (rating {rating_label}). Is this you?")


def onboarding_setup_choice_message() -> str:
    """Build the two-button setup choice prompt."""
    return "How would you like to set things up?"


def onboarding_all_set_message(
    handle: str,
    daily_target: int,
    reminder_start_minute: int,
    final_call_minute: int,
    min_rating: int,
) -> str:
    """Build the 3-line plain-English completion message (no buddy option)."""
    safe_handle = html.escape(handle or "coder")
    prob_word = "problem" if daily_target == 1 else "problems"
    start_str = format_minute_short(reminder_start_minute)
    final_str = format_minute_short(final_call_minute)
    rating_str = "any rating" if min_rating == 0 else f"problems rated {min_rating}+"
    return _clamp_message(
        f"You're all set, {safe_handle}!\n"
        f"{daily_target} {prob_word} a day, I'll start nudging you at {start_str} IST, "
        f"final call at {final_str} IST, counting {rating_str}.\n"
        "You can change everything anytime in /settings."
    )


def recommend_problem_message(
    problem: dict[str, object],
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    widened_from: str | None = None,
) -> str:
    """Build HTML problem recommendation card including rating range line."""
    safe_name = html.escape(str(problem["name"]))
    raw_tags = problem.get("tags") or []
    tags_list = (
        [html.escape(str(t)) for t in raw_tags]
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes))
        else []
    )
    tags_str = ", ".join(tags_list) if tags_list else "none"
    rating = problem.get("rating")
    rating_str = str(rating) if rating is not None else "unrated"
    link = f"https://codeforces.com/problemset/problem/{problem['contest_id']}/{problem['index']}"
    safe_range = html.escape(range_label or "Auto")
    range_note = " (widened ±200)" if widened_from else ""

    lines = [f"🎯 <b>{safe_name}</b>"]
    if active_tag:
        lines.append(f"🏷️ Filter: <code>{html.escape(active_tag)}</code>")
    lines.extend(
        [
            f"📊 Rating: {rating_str}",
            f"🎚 Range: {safe_range}{range_note}",
            f"🏷️ Tags: {tags_str}",
            f"🔗 {html.escape(link)}",
        ]
    )
    return _clamp_message("\n".join(lines))


def no_recommend_message(
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    already_widened: bool = False,
) -> str:
    """Build HTML message when no unsolved problem matches a custom or Auto range."""
    safe_range = html.escape(range_label or "Auto")
    if range_label == "Auto":
        return _clamp_message(
            "😅 No matching unsolved problem found right now. "
            "Try a different tag or adjust your range in Settings."
        )
    if active_tag:
        safe_tag = html.escape(active_tag)
        if already_widened:
            return _clamp_message(
                f"😅 No unsolved problems found for {safe_tag} in {safe_range} "
                "(even after widening by 200)."
            )
        return _clamp_message(
            f"😅 No unsolved problems found for {safe_tag} in {safe_range}."
        )
    if already_widened:
        return _clamp_message(
            f"😅 No unsolved problems found in {safe_range} (even after widening by 200)."
        )
    return _clamp_message(f"😅 No unsolved problems found in {safe_range}.")


def help_message() -> str:
    """Build a short plain-English HTML list of what GrindSolve can do."""
    return _clamp_message(
        "📖 <b>What GrindSolve can do</b>\n\n"
        "/start — set up your account or open the main menu\n"
        "/streak — check today's progress, 7-day strip, and current streak\n"
        "/recommend — get an unsolved Codeforces problem matched to you\n"
        "/leaderboard — see how your streak ranks against others\n"
        "/contests — see upcoming Codeforces contests (or /contests all)\n"
        "/settings — change daily goal, reminders, contests, and rules\n"
        "/syncstreak — recalculate your streak from solved history\n"
        "/register &lt;handle&gt; — link or switch your Codeforces handle\n"
        "/cancel — cancel setup in progress\n"
        "/menu — open the interactive menu\n"
        "/help — show this help list\n\n"
        "All times are in IST. "
        "Use the buttons at the bottom, or the ☰ menu next to the message box."
    )


def recommend_problem_message(
    problem: dict[str, object],
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    widened_from: str | None = None,
) -> str:
    """Build HTML problem recommendation card including rating range line."""
    safe_name = html.escape(str(problem["name"]))
    raw_tags = problem.get("tags") or []
    tags_list = (
        [html.escape(str(t)) for t in raw_tags]
        if isinstance(raw_tags, Sequence) and not isinstance(raw_tags, (str, bytes))
        else []
    )
    tags_str = ", ".join(tags_list) if tags_list else "none"
    rating = problem.get("rating")
    rating_str = str(rating) if rating is not None else "unrated"
    link = f"https://codeforces.com/problemset/problem/{problem['contest_id']}/{problem['index']}"
    safe_range = html.escape(range_label or "Auto")
    range_note = " (widened ±200)" if widened_from else ""

    lines = [f"🎯 <b>{safe_name}</b>"]
    if active_tag:
        lines.append(f"🏷️ Filter: <code>{html.escape(active_tag)}</code>")
    lines.extend(
        [
            f"📊 Rating: {rating_str}",
            f"🎚 Range: {safe_range}{range_note}",
            f"🏷️ Tags: {tags_str}",
            f"🔗 {html.escape(link)}",
        ]
    )
    return _clamp_message("\n".join(lines))


def no_recommend_message(
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    already_widened: bool = False,
) -> str:
    """Build HTML message when no unsolved problem matches a custom or Auto range."""
    safe_range = html.escape(range_label or "Auto")
    if range_label == "Auto":
        return _clamp_message(
            "😅 No matching unsolved problem found right now. "
            "Try a different tag or adjust your range in Settings."
        )
    if active_tag:
        safe_tag = html.escape(active_tag)
        if already_widened:
            return _clamp_message(
                f"😅 No unsolved problems found for {safe_tag} in {safe_range} "
                "(even after widening by 200)."
            )
        return _clamp_message(
            f"😅 No unsolved problems found for {safe_tag} in {safe_range}."
        )
    if already_widened:
        return _clamp_message(
            f"😅 No unsolved problems found in {safe_range} (even after widening by 200)."
        )
    return _clamp_message(f"😅 No unsolved problems found in {safe_range}.")
