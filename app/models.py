"""SQLAlchemy 2.x ORM models for users, daily logs, solved problems, and problem cache."""

from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class User(Base):
    """Registered Telegram user and their Codeforces accountability settings."""

    __tablename__ = "users"

    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    cf_handle: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    min_rating: Mapped[int] = mapped_column(
        Integer, nullable=False, default=800, server_default="800"
    )
    daily_target: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    reminder_start_time: Mapped[str] = mapped_column(
        String(5), nullable=False, default="18:00", server_default="18:00"
    )
    final_call_time: Mapped[str] = mapped_column(
        String(5), nullable=False, default="22:00", server_default="22:00"
    )
    buddy_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    current_streak: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    longest_streak: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    count_repeats: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    count_attempts: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    reminders_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    reminder_start_minute: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1080, server_default="1080"
    )
    reminder_interval_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default="60"
    )
    final_call_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    final_call_minute: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1320, server_default="1320"
    )
    contest_alerts_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    contest_divs: Mapped[str] = mapped_column(
        String, nullable=False, default="3,4", server_default="3,4"
    )
    contest_alert_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    contest_alert_hour: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    recommend_min: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    recommend_max: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    daily_logs: Mapped[list["DailyLog"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    solved_problems: Mapped[list["SolvedProblem"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class DailyLog(Base):
    """Per-user daily accountability status for a single IST calendar date."""

    __tablename__ = "daily_logs"
    __table_args__ = (
        UniqueConstraint("telegram_chat_id", "log_date", name="uq_daily_logs_user_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.telegram_chat_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    log_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="PENDING", server_default="PENDING"
    )
    problems_solved_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    reminders_sent: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    last_reminded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    completion_notified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    user: Mapped["User"] = relationship(back_populates="daily_logs")


class SolvedProblem(Base):
    """Accepted Codeforces problems recorded per user."""

    __tablename__ = "solved_problems"
    __table_args__ = (
        UniqueConstraint(
            "telegram_chat_id", "problem_key", name="uq_solved_problems_user_problem"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_chat_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.telegram_chat_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Format: "{contestId}{index}" when contestId exists, else "{name}:{rating}"
    problem_key: Mapped[str] = mapped_column(String(255), nullable=False)
    problem_name: Mapped[str] = mapped_column(String(255), nullable=False)
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tags: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    solved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    user: Mapped["User"] = relationship(back_populates="solved_problems")


class ProblemCache(Base):
    """Cached Codeforces problemset metadata for recommendations and filtering."""

    __tablename__ = "problems_cache"

    problem_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    rating: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    tags: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    contest_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    index: Mapped[str] = mapped_column(String(16), nullable=False, default="", server_default="")
    solved_count: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    last_synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class ContestAlert(Base):
    """Tracks sent contest alerts per user (or legacy global NULL chat_id)."""

    __tablename__ = "contest_alerts"
    __table_args__ = (
        UniqueConstraint(
            "contest_id",
            "kind",
            "chat_id",
            name="uq_contest_alerts_contest_kind_chat",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    contest_id: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class SystemState(Base):
    """Key-value operational state (last tick time, failure counters, alert cooldowns)."""

    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class NotificationSent(Base):
    """Deduplication ledger guaranteeing each scheduled notification slot sends at most once."""

    __tablename__ = "notifications_sent"
    __table_args__ = (
        UniqueConstraint(
            "telegram_chat_id",
            "kind",
            "period_key",
            name="uq_notifications_sent_chat_kind_period",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    period_key: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
