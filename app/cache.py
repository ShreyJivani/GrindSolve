"""Codeforces problem cache synchronization, tag discovery, and recommendations."""

from collections import Counter
from datetime import datetime
import logging
import random
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.codeforces import CFRateLimited, CFUnavailable, fetch_problemset
from app.models import ProblemCache, SolvedProblem, User
from app.timeutils import IST, now_ist as current_now_ist

logger = logging.getLogger(__name__)


def _to_ist(dt: datetime) -> datetime:
    """Return a timezone-aware IST datetime."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def sync_problems_cache(db: Session, *, commit: bool = True) -> str:
    """Fetch full Codeforces problemset and bulk upsert into problems_cache."""
    try:
        problems = fetch_problemset()
    except (CFRateLimited, CFUnavailable) as exc:
        logger.warning("Codeforces busy during problemset sync: %s", exc)
        return "skipped"
    if problems is None:
        return "skipped"

    try:
        synced_at = current_now_ist()

        # Deduplicate by problem_key before PostgreSQL ON CONFLICT DO UPDATE.
        rows_by_key: dict[str, dict[str, Any]] = {}
        for item in problems:
            key = str(item.get("key") or "")[:255]
            if not key:
                continue
            rows_by_key[key] = {
                "problem_key": key,
                "name": str(item.get("name") or "")[:255],
                "rating": item.get("rating"),
                "tags": ",".join(str(t) for t in (item.get("tags") or [])),
                "contest_id": item.get("contestId"),
                "index": str(item.get("index") or "")[:16],
                "solved_count": item.get("solved_count"),
                "last_synced_at": synced_at,
            }

        rows = list(rows_by_key.values())
        chunk_size = 500
        if commit:
            for i in range(0, len(rows), chunk_size):
                stmt = pg_insert(ProblemCache).values(rows[i : i + chunk_size])
                upsert_stmt = stmt.on_conflict_do_update(
                    index_elements=[ProblemCache.problem_key],
                    set_={
                        "name": stmt.excluded.name,
                        "rating": stmt.excluded.rating,
                        "tags": stmt.excluded.tags,
                        "contest_id": stmt.excluded.contest_id,
                        "index": stmt.excluded.index,
                        "solved_count": stmt.excluded.solved_count,
                        "last_synced_at": stmt.excluded.last_synced_at,
                    },
                )
                db.execute(upsert_stmt)
            db.commit()
        else:
            with db.begin_nested():
                for i in range(0, len(rows), chunk_size):
                    stmt = pg_insert(ProblemCache).values(rows[i : i + chunk_size])
                    upsert_stmt = stmt.on_conflict_do_update(
                        index_elements=[ProblemCache.problem_key],
                        set_={
                            "name": stmt.excluded.name,
                            "rating": stmt.excluded.rating,
                            "tags": stmt.excluded.tags,
                            "contest_id": stmt.excluded.contest_id,
                            "index": stmt.excluded.index,
                            "solved_count": stmt.excluded.solved_count,
                            "last_synced_at": stmt.excluded.last_synced_at,
                        },
                    )
                    db.execute(upsert_stmt)
        return "synced"
    except Exception:
        if commit:
            db.rollback()
        logger.exception("Failed syncing problems_cache")
        return "skipped"


def cache_needs_sync(db: Session, now_ist: datetime) -> bool:
    """Return True if cache is empty or newest sync is from an earlier IST day at/after 03:00."""
    current_ist = _to_ist(now_ist)
    newest_sync = db.scalar(select(func.max(ProblemCache.last_synced_at)))
    if newest_sync is None:
        return True

    newest_ist = _to_ist(newest_sync)
    return newest_ist.date() < current_ist.date() and current_ist.hour >= 3


def known_tags(db: Session) -> list[str]:
    """Return sorted list of all distinct problem tags present in problems_cache."""
    tag_set: set[str] = set()
    for tags_str in db.scalars(select(ProblemCache.tags)):
        if not tags_str:
            continue
        for raw_tag in tags_str.split(","):
            cleaned = raw_tag.strip()
            if cleaned:
                tag_set.add(cleaned)
    return sorted(tag_set)


def top_tags(db: Session, limit: int = 12) -> list[str]:
    """Return up to `limit` most common tags in problems_cache ordered by frequency."""
    counts: Counter[str] = Counter()
    for tags_str in db.scalars(select(ProblemCache.tags)):
        if not tags_str:
            continue
        for raw_tag in tags_str.split(","):
            cleaned = raw_tag.strip()
            if cleaned:
                counts[cleaned] += 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))
    return [tag for tag, _ in ranked[: max(0, limit)]]


def recommend_problem(
    db: Session,
    user: User,
    tag: str | None = None,
    rating_range: tuple[int, int] | None = None,
    widen: int = 0,
) -> dict[str, Any] | None:
    """Pick an unsolved rated problem matching tag and Auto, saved custom, or one-off range."""
    if rating_range is not None:
        is_custom = True
        eff_min = max(800, min(3500, int(rating_range[0])))
        eff_max = max(eff_min, min(3500, int(rating_range[1])))
    elif user.recommend_min is not None and user.recommend_max is not None:
        is_custom = True
        eff_min = max(800, min(3500, int(user.recommend_min)))
        eff_max = max(eff_min, min(3500, int(user.recommend_max)))
    else:
        is_custom = False
        low = user.min_rating if (user.min_rating is not None and user.min_rating > 0) else 800

    widen_pts = max(0, int(widen))
    target_tag = tag.strip().lower() if tag and tag.strip() else None

    solved_keys = set(
        db.scalars(
            select(SolvedProblem.problem_key).where(
                SolvedProblem.telegram_chat_id == user.telegram_chat_id
            )
        )
    )

    if is_custom:
        query_min = max(800, eff_min - widen_pts)
        query_max = min(3500, eff_max + widen_pts)
        filters = [
            ProblemCache.rating.is_not(None),
            ProblemCache.rating >= query_min,
            ProblemCache.rating <= query_max,
            ProblemCache.contest_id.is_not(None),
        ]
    else:
        filters = [
            ProblemCache.rating.is_not(None),
            ProblemCache.rating >= low,
            ProblemCache.contest_id.is_not(None),
        ]

    rated_problems = list(db.scalars(select(ProblemCache).where(*filters)))

    candidates: list[ProblemCache] = []
    for prob in rated_problems:
        if prob.problem_key in solved_keys:
            continue
        if target_tag is not None:
            prob_tags = {t.strip().lower() for t in prob.tags.split(",") if t.strip()}
            if target_tag not in prob_tags:
                continue
        candidates.append(prob)

    if not candidates:
        return None

    matches: list[ProblemCache] = []
    if is_custom:
        if widen_pts <= 0:
            matches = [
                c for c in candidates if c.rating is not None and eff_min <= int(c.rating) <= eff_max
            ]
        else:
            upper_limit = min(eff_max + widen_pts, 3500)
            matches = [
                c
                for c in candidates
                if c.rating is not None and eff_min <= int(c.rating) <= upper_limit
            ]
            if not matches:
                lower_limit = max(800, eff_min - widen_pts)
                matches = [
                    c
                    for c in candidates
                    if c.rating is not None and lower_limit <= int(c.rating) <= upper_limit
                ]
    else:
        upper = min(low + 200, 3500)
        while True:
            matches = [c for c in candidates if c.rating is not None and c.rating <= upper]
            if matches or upper >= 3500:
                break
            upper = min(upper + 200, 3500)

    if not matches:
        return None

    weights = [max(1, (c.solved_count or 0) + 1) for c in matches]
    chosen = random.choices(matches, weights=weights, k=1)[0]
    tags_list = [t.strip() for t in chosen.tags.split(",") if t.strip()]

    return {
        "key": chosen.problem_key,
        "name": chosen.name,
        "rating": chosen.rating,
        "tags": tags_list,
        "contest_id": chosen.contest_id,
        "index": chosen.index,
        "solved_count": chosen.solved_count,
    }
