"""Smoke-test script to verify Neon PostgreSQL connectivity and ORM CRUD."""

from pathlib import Path
import sys

# Ensure the repository root is on sys.path when executed as `python scripts/check_db.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.database import SessionLocal, init_db
from app.models import User
from scripts._test_lock import test_lock

TEST_CHAT_ID = -999999999


def main() -> None:
    """Create tables, insert a test user, read it back, delete it, and print DB OK."""
    with test_lock():
        init_db()

        with SessionLocal() as db:
            # Clean up any leftover row from a previously interrupted run.
            existing = db.get(User, TEST_CHAT_ID)
            if existing is not None:
                db.delete(existing)
                db.commit()

            test_user = User(telegram_chat_id=TEST_CHAT_ID)
            db.add(test_user)
            db.commit()

            try:
                fetched = db.get(User, TEST_CHAT_ID)
                if fetched is None or fetched.telegram_chat_id != TEST_CHAT_ID:
                    raise RuntimeError("Inserted test user could not be read back from database.")
            finally:
                row = db.get(User, TEST_CHAT_ID)
                if row is not None:
                    db.delete(row)
                    db.commit()

        print("DB OK")


if __name__ == "__main__":
    main()
