"""CLI helper to send a real test message to a registered user by Codeforces handle."""

from pathlib import Path
import sys

# Ensure the repository root is on sys.path when invoked as `python scripts/send_test_message.py <cf_handle>`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import User
from app.telegram_send import send_message


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].strip():
        print("Usage: python scripts/send_test_message.py <cf_handle>", file=sys.stderr)
        return 1

    handle = sys.argv[1].strip()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(func.lower(User.cf_handle) == handle.lower()))

    if user is None:
        print(f"No user registered with cf_handle='{handle}'.", file=sys.stderr)
        return 1

    result = send_message(user.telegram_chat_id, "✅ Test message from GrindSolve")
    print(f"send_message(chat_id={user.telegram_chat_id}) -> {result}")
    return 0 if result == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
