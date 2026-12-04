"""LOCAL TESTING ONLY: runs the Telegram bot with long-polling.

Production will use Telegram webhooks in Phase 2; this script exists only
so we can test bot commands locally before deploying.
"""

import logging
from pathlib import Path
import sys

# Ensure the repository root is on sys.path when invoked as `python scripts/run_local_bot.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.bot import build_application
from app.database import init_db


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    init_db()
    application = build_application(force_ipv4=True)
    print("Bot polling started locally (Ctrl+C to stop)...")
    application.run_polling(bootstrap_retries=-1)


if __name__ == "__main__":
    main()
