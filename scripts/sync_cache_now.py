"""CLI script to sync Codeforces problemset into Neon problems_cache once."""

from pathlib import Path
import sys

# Ensure the repository root is on sys.path when invoked as `python scripts/sync_cache_now.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import func, select

from app.cache import sync_problems_cache
from app.database import SessionLocal, init_db
from app.models import ProblemCache


def main() -> int:
    init_db()
    with SessionLocal() as db:
        status = sync_problems_cache(db)
        total = db.scalar(select(func.count()).select_from(ProblemCache)) or 0
        samples = list(
            db.scalars(
                select(ProblemCache)
                .where(ProblemCache.rating.is_not(None))
                .order_by(ProblemCache.solved_count.desc().nullslast())
                .limit(3)
            )
        )

    print(f"sync_problems_cache -> {status} | total cached={total}")
    print("Sample rows:")
    for row in samples:
        print(
            f"  - [{row.problem_key}] {row.name} | rating={row.rating} "
            f"| solved_count={row.solved_count} | tags={row.tags}"
        )
    return 0 if status == "synced" else 1


if __name__ == "__main__":
    raise SystemExit(main())
