"""Simple file lock preventing concurrent execution of verification scripts."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import time

LOCK_PATH = Path(__file__).resolve().parent / ".test_lock"
LOCK_MAX_AGE_SECONDS = 15 * 60


def _try_create_lock(lock_path: Path) -> bool:
    """Atomically create lock_path; return True if acquired or False if it already exists."""
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False

    try:
        payload = f"pid={os.getpid()} started_at={datetime.now(timezone.utc).isoformat()}\n"
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    return True


def acquire_test_lock(lock_path: Path = LOCK_PATH) -> None:
    """Acquire the test lock file or print a notice and exit if another active run holds it."""
    if _try_create_lock(lock_path):
        return

    try:
        age_seconds = time.time() - lock_path.stat().st_mtime
    except FileNotFoundError:
        if _try_create_lock(lock_path):
            return
        print("another test run is active")
        raise SystemExit(1)

    if age_seconds > LOCK_MAX_AGE_SECONDS:
        try:
            lock_path.unlink()
        except FileNotFoundError:
            pass
        if _try_create_lock(lock_path):
            return

    print("another test run is active")
    raise SystemExit(1)


def release_test_lock(lock_path: Path = LOCK_PATH) -> None:
    """Release the lock file if still present."""
    try:
        lock_path.unlink()
    except FileNotFoundError:
        pass


@contextmanager
def test_lock(lock_path: Path = LOCK_PATH) -> Iterator[None]:
    """Acquire scripts/.test_lock at entry and release only our own lock in finally."""
    acquire_test_lock(lock_path)
    try:
        yield
    finally:
        release_test_lock(lock_path)
