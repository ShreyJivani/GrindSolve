"""CLI smoke-test for the Codeforces API client (no database usage)."""

from datetime import datetime
from pathlib import Path
import sys

# Ensure repository root is importable when invoked as `python scripts/check_cf.py`.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.codeforces import (
    fetch_recent_submissions,
    todays_new_solves,
    verify_handle,
)
from app.timeutils import IST
from scripts._test_lock import test_lock


def main() -> int:
    if len(sys.argv) < 2 or len(sys.argv) > 3:
        print("Usage: python scripts/check_cf.py <handle> [min_rating]", file=sys.stderr)
        return 1

    handle = sys.argv[1]
    min_rating: int | None = None
    if len(sys.argv) == 3:
        try:
            min_rating = int(sys.argv[2])
        except ValueError:
            print(f"Invalid min_rating '{sys.argv[2]}': must be an integer.", file=sys.stderr)
            return 1

    status = verify_handle(handle)
    print(f"Handle '{handle}': {status}")
    if status != "valid":
        return 0 if status == "not_found" else 1

    submissions = fetch_recent_submissions(handle, count=100)
    if submissions is None:
        print("Failed to fetch recent submissions from Codeforces.")
        return 1

    print("\nLast 5 submissions:")
    if not submissions:
        print("  (none)")
    for sub in submissions[:5]:
        problem = sub.get("problem") or {}
        name = problem.get("name", "<unknown>")
        verdict = sub.get("verdict") or "TESTING"
        ts = sub.get("creationTimeSeconds")
        if isinstance(ts, (int, float)):
            ist_str = datetime.fromtimestamp(ts, tz=IST).strftime("%Y-%m-%d %H:%M:%S IST")
        else:
            ist_str = "<unknown time>"
        print(f"  - {name} | {verdict} | {ist_str}")

    solves = todays_new_solves(submissions, already_solved_keys=set(), min_rating=min_rating)
    rating_label = str(min_rating) if min_rating and min_rating > 0 else "none"
    print(f"\nToday's qualifying new solves (IST, min_rating={rating_label}): {len(solves)}")
    for item in solves:
        solved_str = item["solved_at"].strftime("%Y-%m-%d %H:%M:%S IST")
        rating_str = str(item["rating"]) if item["rating"] is not None else "unrated"
        tags_str = ", ".join(item["tags"]) if item["tags"] else "-"
        print(
            f"  - [{item['key']}] {item['name']} (rating={rating_str}, tags={tags_str}) @ {solved_str}"
        )

    return 0


if __name__ == "__main__":
    with test_lock():
        raise SystemExit(main())
