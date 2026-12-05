"""Verify Step G1 schema columns and constraints on Neon PostgreSQL."""

from pathlib import Path
import sys

# Ensure the repository root is on sys.path when invoked as `python scripts/check_g1_schema.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import text

from app.database import engine
from scripts._test_lock import test_lock

EXPECTED_USER_COLUMNS = [
    "reminders_enabled",
    "reminder_start_minute",
    "reminder_interval_minutes",
    "final_call_enabled",
    "final_call_minute",
    "contest_alerts_enabled",
    "contest_divs",
    "contest_alert_day",
    "contest_alert_hour",
]


def main() -> int:
    with test_lock():
        missing = False
        with engine.connect() as conn:
            user_cols = {
                row[0]
                for row in conn.execute(
                    text(
                        """
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'users'
                        """
                    )
                )
            }
            ca_cols = {
                row[0]
                for row in conn.execute(
                    text(
                        """
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'contest_alerts'
                        """
                    )
                )
            }
            unique_rows = conn.execute(
                text(
                    """
                    SELECT tc.constraint_name, kcu.column_name
                    FROM information_schema.table_constraints tc
                    JOIN information_schema.key_column_usage kcu
                      ON tc.constraint_name = kcu.constraint_name
                     AND tc.table_schema = kcu.table_schema
                     AND tc.table_name = kcu.table_name
                    WHERE tc.table_schema = 'public'
                      AND tc.table_name = 'contest_alerts'
                      AND tc.constraint_type = 'UNIQUE'
                    ORDER BY tc.constraint_name, kcu.ordinal_position
                    """
                )
            ).fetchall()

        constraints_by_name: dict[str, list[str]] = {}
        for cname, col in unique_rows:
            constraints_by_name.setdefault(cname, []).append(col)

        for col in EXPECTED_USER_COLUMNS:
            status = "OK" if col in user_cols else "MISSING"
            print(f"users.{col}: {status}")
            if status == "MISSING":
                missing = True

        ca_chat_status = "OK" if "chat_id" in ca_cols else "MISSING"
        print(f"contest_alerts.chat_id: {ca_chat_status}")
        if ca_chat_status == "MISSING":
            missing = True

        has_uq = any(
            cols == ["contest_id", "kind", "chat_id"] or set(cols) == {"contest_id", "kind", "chat_id"}
            for cols in constraints_by_name.values()
        )
        uq_status = "OK" if has_uq else "MISSING"
        print(f"contest_alerts.UNIQUE(contest_id, kind, chat_id): {uq_status}")
        if uq_status == "MISSING":
            missing = True

        if missing:
            return 1
        print("ALL G1 SCHEMA CHECKS PASSED")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
