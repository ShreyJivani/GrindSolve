"""Pure Telegram UI builders returning (html_text, InlineKeyboardMarkup)."""

import html
from typing import Any
from urllib.parse import quote

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from app.messages import (
    no_recommend_message,
    onboarding_all_set_message,
    onboarding_ask_handle_message,
    onboarding_confirm_handle_message,
    onboarding_setup_choice_message,
    recommend_problem_message,
    welcome_message,
)
from app.models import User
from app.onboarding import Q1_OPTIONS, Q2_OPTIONS, Q3_OPTIONS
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
    "other": "Other (Global, CodeTON...)",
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


def build_reminder_reply_markup_dict() -> dict[str, Any]:
    """Return plain JSON inline keyboard dict for telegram_send.send_message."""
    return {
        "inline_keyboard": [
            [
                {"text": "🔄 Check now", "callback_data": "chk:now"},
                {"text": "💡 Give me a problem", "callback_data": "rec:more"},
            ]
        ]
    }


def build_reminder_markup() -> InlineKeyboardMarkup:
    """Return PTB InlineKeyboardMarkup matching reminder quick-action buttons."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Check now", callback_data="chk:now"),
                InlineKeyboardButton("💡 Give me a problem", callback_data="rec:more"),
            ]
        ]
    )


def build_welcome_new_screen() -> tuple[str, InlineKeyboardMarkup]:
    """Build onboarding welcome screen for brand-new unregistered users."""
    return (
        welcome_message(),
        InlineKeyboardMarkup([[InlineKeyboardButton("Let's go", callback_data="ob:go")]]),
    )


def build_unregistered_screen() -> tuple[str, InlineKeyboardMarkup]:
    """Build friendly nudge asking an unregistered user to start setup."""
    text = "You're not set up yet — it takes under a minute to link your Codeforces account."
    return (
        text,
        InlineKeyboardMarkup([[InlineKeyboardButton("Let's go", callback_data="ob:go")]]),
    )


def build_onboarding_ask_handle_screen(
    prompt_text: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Prompt for Codeforces handle with a Cancel button."""
    text = prompt_text if prompt_text is not None else onboarding_ask_handle_message()
    return (
        text,
        InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="ob:cancel")]]),
    )


def build_onboarding_confirm_screen(
    handle: str, rating: int | None
) -> tuple[str, InlineKeyboardMarkup]:
    """Build handle confirmation prompt with Yes/No buttons."""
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
    """Build the two-button setup choice screen."""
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
    """Quick setup Q1: daily target (1 / 2 / 3) plus Back."""
    buttons = [
        InlineKeyboardButton(
            f"✅ {n}" if selected == n else str(n),
            callback_data=f"ob:q1:{n}",
        )
        for n in Q1_OPTIONS
    ]
    return (
        "How many problems a day?",
        InlineKeyboardMarkup(
            [
                buttons,
                [InlineKeyboardButton("⬅ Back", callback_data="ob:q1:back")],
            ]
        ),
    )


def build_onboarding_q2_screen(selected: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Quick setup Q2: reminder start time (4 PM / 6 PM / 8 PM IST) plus Back."""
    buttons = [
        InlineKeyboardButton(
            f"✅ {label}" if selected == mins else label,
            callback_data=f"ob:q2:{mins}",
        )
        for mins, label in Q2_OPTIONS
    ]
    return (
        "When should I start reminding you? (IST)",
        InlineKeyboardMarkup(
            [
                buttons,
                [InlineKeyboardButton("⬅ Back", callback_data="ob:q2:back")],
            ]
        ),
    )


def build_onboarding_q3_screen(selected: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """Quick setup Q3: final call time (9 PM / 10 PM / 11 PM IST) plus Back."""
    buttons = [
        InlineKeyboardButton(
            f"✅ {label}" if selected == mins else label,
            callback_data=f"ob:q3:{mins}",
        )
        for mins, label in Q3_OPTIONS
    ]
    return (
        "When is your final call? (IST)",
        InlineKeyboardMarkup(
            [
                buttons,
                [InlineKeyboardButton("⬅ Back", callback_data="ob:q3:back")],
            ]
        ),
    )


def build_onboarding_all_set_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the 3-line 'You're all set' screen with no buddy option."""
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


def build_error_screen(back_callback: str = "m:home") -> tuple[str, InlineKeyboardMarkup]:
    """Build generic error fallback screen with a Back button."""
    return (
        "⚠️ Something went wrong, please try again.",
        InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data=back_callback)]]),
    )


def build_action_result(
    text: str,
    *,
    back_callback: str = "m:home",
    back_label: str = "⬅ Menu",
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
    is_html: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render command output for HTML and attach navigation button(s)."""
    rows: list[list[InlineKeyboardButton]] = list(extra_rows or [])
    rows.append([InlineKeyboardButton(back_label, callback_data=back_callback)])
    rendered = text if is_html else html.escape(text)
    return rendered, InlineKeyboardMarkup(rows)


def build_main_menu(
    user: User,
    *,
    solved_today: int = 0,
    today_status: str = "PENDING",
    public_url: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the interactive main menu from the user's cached DB state."""
    handle = user.cf_handle or "coder"
    safe_handle = html.escape(handle)
    safe_status = html.escape(today_status)
    goal = user.daily_target if (user.daily_target is not None and user.daily_target > 0) else 1
    current_streak = 0 if user.current_streak is None else int(user.current_streak)
    longest_streak = 0 if user.longest_streak is None else int(user.longest_streak)

    text = (
        f"👋 <b>Hi, {safe_handle}!</b>\n"
        f"🔥 Streak: <b>{current_streak}</b> day(s) (best: {longest_streak})\n"
        f"📅 Today ({safe_status}): <b>{solved_today} of {goal}</b> solved today"
    )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("📊 Streak", callback_data="m:streak"),
            InlineKeyboardButton("💡 Recommend", callback_data="m:rec"),
        ],
        [
            InlineKeyboardButton("🏆 Leaderboard", callback_data="m:lb"),
            InlineKeyboardButton("📅 Contests", callback_data="m:contests"),
        ],
        [
            InlineKeyboardButton("🔄 Sync streak", callback_data="m:sync"),
            InlineKeyboardButton("⚙️ Settings", callback_data="s:home"),
        ],
    ]

    cleaned_url = public_url.strip().rstrip("/")
    if cleaned_url.startswith("https://") and user.cf_handle:
        dashboard_url = f"{cleaned_url}/?h={quote(user.cf_handle, safe='')}"
        rows.append([InlineKeyboardButton("📈 Dashboard", url=dashboard_url)])

    return text, InlineKeyboardMarkup(rows)


def build_settings_home(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Settings Home summary screen and category buttons."""
    s = get_settings(user)
    safe_handle = html.escape(user.cf_handle or "coder")
    target = 1 if user.daily_target is None else int(user.daily_target)
    rating_val = 800 if user.min_rating is None else int(user.min_rating)
    min_rating = "None (0)" if rating_val == 0 else str(rating_val)
    rem_state = "ON" if s["reminders_enabled"] else "OFF"
    rem_start = format_minute(s["reminder_start_minute"])
    rem_interval = describe_interval(s["reminder_interval_minutes"])
    fc_state = "ON" if s["final_call_enabled"] else "OFF"
    fc_time = format_minute(s["final_call_minute"])
    ca_state = "ON" if s["contest_alerts_enabled"] else "OFF"
    ca_divs = html.escape(format_contest_divs(s["contest_divs"]))
    timing_parts = []
    if s["contest_alert_day"]:
        timing_parts.append("1 day")
    if s["contest_alert_hour"]:
        timing_parts.append("1 hour")
    ca_timing = ", ".join(timing_parts) if timing_parts else "none"
    repeats = "ON" if user.count_repeats else "OFF"
    attempts = "ON" if user.count_attempts else "OFF"
    rec_range = html.escape(describe_recommend_range(user))
    buddy = f"<code>{user.buddy_chat_id}</code>" if user.buddy_chat_id is not None else "not set"

    text = (
        f"⚙️ <b>Settings for {safe_handle}</b>\n\n"
        f"• <b>Reminders:</b> {rem_state} ({rem_start} IST, {rem_interval})\n"
        f"• <b>Final call:</b> {fc_state} ({fc_time} IST)\n"
        f"• <b>Daily goal:</b> {target} problem(s), min rating {min_rating}\n"
        f"• <b>Contest alerts:</b> {ca_state} ({ca_divs}; {ca_timing} before)\n"
        f"• <b>Streak rules:</b> repeats {repeats}, attempts {attempts}\n"
        f"• <b>Recommendations:</b> {rec_range}\n"
        f"• <b>Buddy:</b> {buddy}"
    )

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⏰ Reminders", callback_data="rem:v"),
                InlineKeyboardButton("🎯 Daily goal", callback_data="goal:v"),
            ],
            [
                InlineKeyboardButton("📅 Contest alerts", callback_data="con:v"),
                InlineKeyboardButton("🔁 Streak rules", callback_data="rule:v"),
            ],
            [
                InlineKeyboardButton("💡 Recommendations", callback_data="rr:v"),
                InlineKeyboardButton("👥 Buddy", callback_data="bud:v"),
            ],
            [InlineKeyboardButton("⬅ Menu", callback_data="m:home")],
        ]
    )
    return text, keyboard


def build_reminders_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Reminders settings editor screen."""
    s = get_settings(user)
    start_str = format_minute(s["reminder_start_minute"])
    fc_str = format_minute(s["final_call_minute"])
    interval_desc = describe_interval(s["reminder_interval_minutes"])
    rem_badge = "🔔 Reminders: ON" if s["reminders_enabled"] else "🔕 Reminders: OFF"
    fc_badge = "🚨 Final call: ON" if s["final_call_enabled"] else "🚨 Final call: OFF"

    text = (
        "⏰ <b>Reminder Settings</b>\n\n"
        f"• <b>Daily reminders:</b> {'ON' if s['reminders_enabled'] else 'OFF'}\n"
        f"• <b>First reminder:</b> {start_str} IST\n"
        f"• <b>Repeat frequency:</b> {interval_desc}\n"
        f"• <b>Final call:</b> {'ON' if s['final_call_enabled'] else 'OFF'} ({fc_str} IST)\n\n"
        "<i>Note: the day always ends at midnight IST.</i>"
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
                InlineKeyboardButton(f"⏰ First reminder: {start_str}", callback_data="rem:noop"),
                InlineKeyboardButton("+30m", callback_data="rem:st:+"),
            ],
            freq_row,
            [InlineKeyboardButton(fc_badge, callback_data="fin:tgl")],
            [
                InlineKeyboardButton("−30m", callback_data="fin:t:-"),
                InlineKeyboardButton(f"🚨 Final call time: {fc_str}", callback_data="rem:noop"),
                InlineKeyboardButton("+30m", callback_data="fin:t:+"),
            ],
            [InlineKeyboardButton("⬅ Back", callback_data="s:home")],
        ]
    )
    return text, keyboard


def build_daily_goal_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Daily Goal settings screen (target 1-10 and minimum rating)."""
    target = 1 if user.daily_target is None else int(user.daily_target)
    rating_val = 800 if user.min_rating is None else int(user.min_rating)
    min_label = "None (0)" if rating_val == 0 else str(rating_val)
    text = (
        "🎯 <b>Daily Goal Settings</b>\n\n"
        f"• <b>Daily target:</b> {target} problem(s) per day (1–10)\n"
        f"• <b>Minimum rating:</b> {min_label} (0 = no minimum, or 800–3500)"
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
            [InlineKeyboardButton("⬅ Back", callback_data="s:home")],
        ]
    )
    return text, keyboard


def build_contest_alerts_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Contest Alerts settings screen with division grid and timing toggles."""
    s = get_settings(user)
    selected_divs = set(s["contest_divs"])
    ca_badge = "🔔 Contest alerts: ON" if s["contest_alerts_enabled"] else "🔕 Contest alerts: OFF"

    text = (
        "📅 <b>Contest Alert Settings</b>\n\n"
        f"• <b>Alerts:</b> {'ON' if s['contest_alerts_enabled'] else 'OFF'}\n"
        f"• <b>Divisions:</b> {html.escape(format_contest_divs(s['contest_divs']))}\n"
        "• <b>Alert timing:</b> "
        + (
            " &amp; ".join(
                p
                for p, enabled in (
                    ("1 day before", s["contest_alert_day"]),
                    ("1 hour before", s["contest_alert_hour"]),
                )
                if enabled
            )
            or "none"
        )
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
            [InlineKeyboardButton("⬅ Back", callback_data="s:home")],
        ]
    )
    return text, keyboard


def build_streak_rules_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Streak Rules toggle screen with explanations."""
    rep_state = "ON" if user.count_repeats else "OFF"
    att_state = "ON" if user.count_attempts else "OFF"
    text = (
        "🔁 <b>Streak Rules</b>\n\n"
        f"• <b>Count repeated problems ({rep_state}):</b> "
        "Re-solving an older problem also counts toward today's goal.\n"
        f"• <b>Count wrong attempts ({att_state}):</b> "
        "Any qualifying submission (including wrong answers) counts toward today's goal.\n\n"
        "<i>Keeping both OFF is the strict default.</i>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🔁 Count repeated problems: {rep_state}",
                    callback_data="rule:rep",
                )
            ],
            [
                InlineKeyboardButton(
                    f"🧪 Count wrong attempts: {att_state}",
                    callback_data="rule:att",
                )
            ],
            [InlineKeyboardButton("⬅ Back", callback_data="s:home")],
        ]
    )
    return text, keyboard


def build_buddy_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Buddy accountability settings screen."""
    buddy_label = (
        f"<code>{user.buddy_chat_id}</code>"
        if user.buddy_chat_id is not None
        else "not set"
    )
    text = (
        "👥 <b>Accountability Buddy</b>\n\n"
        f"• <b>Current buddy:</b> {buddy_label}\n\n"
        "Your buddy receives an alert if you miss your daily goal."
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton("🔗 Create invite link", callback_data="bud:inv")]
    ]
    if user.buddy_chat_id is not None:
        rows.append([InlineKeyboardButton("❌ Remove buddy", callback_data="bud:off")])
    rows.append([InlineKeyboardButton("⬅ Back", callback_data="s:home")])
    return text, InlineKeyboardMarkup(rows)


def build_buddy_invite_link_screen(invite_url: str) -> tuple[str, InlineKeyboardMarkup]:
    """Build the invite link share screen."""
    safe_url = html.escape(invite_url)
    text = (
        "🔗 <b>Buddy Invite Link</b>\n\n"
        "Send this link to your buddy. When they open it and tap <b>Accept</b>, "
        "they'll be set as your accountability buddy:\n\n"
        f"{safe_url}"
    )
    return text, InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="bud:v")]])


def build_buddy_remove_confirm_screen(buddy_chat_id: int | None) -> tuple[str, InlineKeyboardMarkup]:
    """Build confirmation prompt before clearing buddy_chat_id."""
    buddy_str = f"<code>{buddy_chat_id}</code>" if buddy_chat_id is not None else "your buddy"
    text = f"❓ Remove {buddy_str} as your accountability buddy?"
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Yes, remove", callback_data="bud:off:y"),
                InlineKeyboardButton("Cancel", callback_data="bud:v"),
            ]
        ]
    )
    return text, keyboard


def build_buddy_request_screen(
    inviter_handle: str, inviter_chat_id: int
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Accept / Decline prompt shown when opening a valid buddy invite."""
    safe_handle = html.escape(inviter_handle)
    text = (
        f"👥 <b>{safe_handle}</b> would like you as their accountability buddy.\n"
        "You'll get a message if they miss a day."
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Accept", callback_data=f"bud:ok:{inviter_chat_id}"),
                InlineKeyboardButton("❌ Decline", callback_data="bud:no"),
            ]
        ]
    )
    return text, keyboard


def _format_rec_callback(
    action: str,
    tag: str | None = None,
    rating_range: tuple[int, int] | None = None,
) -> tuple[str, bool]:
    """Encode 'rec:<action>[:<tag>[:<min>-<max>]]' within 64 bytes without truncating tags."""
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
        assert len(candidate.encode("utf-8")) <= 64
        return candidate, False

    fallback = f"rec:{action}::{range_part}" if range_part else f"rec:{action}"
    assert len(fallback.encode("utf-8")) <= 64
    return fallback, True


def build_recommend_range_screen(user: User) -> tuple[str, InlineKeyboardMarkup]:
    """Build the '💡 Recommendations' range editor screen."""
    is_auto = user.recommend_min is None or user.recommend_max is None
    eff_min, eff_max = effective_recommend_bounds(user)
    if is_auto:
        mode_desc = f"Auto ({eff_min}-{eff_max}, widens up to 3500)"
    else:
        mode_desc = f"Custom ({eff_min}-{eff_max}, strict)"

    text = (
        "💡 <b>Recommendations</b>\n\n"
        f"• <b>Current mode:</b> {html.escape(mode_desc)}\n\n"
        "<i>Separate from your streak minimum rating. Custom ranges are strict unless widened.</i>"
    )

    auto_btn = InlineKeyboardButton(
        "🎯 Auto ✅" if is_auto else "🎯 Auto",
        callback_data="rr:auto",
    )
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
        [InlineKeyboardButton("⬅ Back", callback_data="s:home")],
    ]
    for row in rows:
        for btn in row:
            if btn.callback_data is not None:
                assert len(btn.callback_data.encode("utf-8")) <= 64
    return text, InlineKeyboardMarkup(rows)


def build_recommend_problem_screen(
    problem: dict[str, Any],
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    one_off_range: tuple[int, int] | None = None,
    widened_from: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build HTML problem recommendation card with Another/Tag/Range/Menu buttons."""
    text = recommend_problem_message(
        problem,
        active_tag=active_tag,
        range_label=range_label,
        widened_from=widened_from,
    )

    more_cb, _ = _format_rec_callback("more", active_tag, one_off_range)
    pick_tag_cb, _ = _format_rec_callback("tag", None, one_off_range)

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎲 Another one", callback_data=more_cb),
                InlineKeyboardButton("🏷 Pick a tag", callback_data=pick_tag_cb),
            ],
            [
                InlineKeyboardButton("🎚 Range", callback_data="rr:v"),
                InlineKeyboardButton("⬅ Menu", callback_data="m:home"),
            ],
        ]
    )
    return text, keyboard


def build_recommend_empty_screen(
    *,
    active_tag: str | None = None,
    range_label: str = "Auto",
    widen_range: tuple[int, int] | None = None,
    already_widened: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build no-match HTML screen with Widen by 200 (for custom ranges), Change range, and Menu."""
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
                InlineKeyboardButton("🎚 Change range", callback_data="rr:v"),
                InlineKeyboardButton("⬅ Menu", callback_data="m:home"),
            ],
        ]
    else:
        pick_tag_cb, _ = _format_rec_callback("tag", None, widen_range if is_custom else None)
        rows = [
            [
                InlineKeyboardButton("🏷 Pick a tag", callback_data=pick_tag_cb),
                InlineKeyboardButton("🎚 Change range", callback_data="rr:v"),
            ],
            [InlineKeyboardButton("⬅ Menu", callback_data="m:home")],
        ]
    return text, InlineKeyboardMarkup(rows)


def build_recommend_tags_screen(
    tags: list[str],
    *,
    one_off_range: tuple[int, int] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build up to 12 tag chips (dropping any exceeding 64-byte callback_data limit)."""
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
    rows.append([InlineKeyboardButton("⬅ Menu", callback_data="m:home")])

    range_note = (
        f" (range {one_off_range[0]}-{one_off_range[1]})"
        if one_off_range is not None
        else ""
    )
    text = (
        f"🏷 <b>Pick a problem tag</b>{html.escape(range_note)}\n\n"
        + ("Choose a tag below to get a matching recommendation:" if safe_buttons else "No tags available yet.")
    )
    return text, InlineKeyboardMarkup(rows)
