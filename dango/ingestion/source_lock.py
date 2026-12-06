"""dango/ingestion/source_lock.py

One sync of a source at a time: an OS file lock held while the source loads.

The lock is ``flock`` (POSIX) or ``msvcrt.locking`` (Windows) on
``.dango/state/sync_locks/source_<name>.lock``. The operating system drops it when the holding
process ends, however it ends, so a dead sync never blocks the next one. The lock files are never
unlinked: a lock is on the file itself, and a new file under the same name would be a second lock.
Only a lock that another sync holds refuses; a lock that cannot be made or taken for any other
reason is logged and the sync runs.
"""

from __future__ import annotations

import errno
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from dango.logging import get_logger
from dango.utils.safe_names import contained_child

logger = get_logger(__name__)

# The words of the refusal text that name this cause, for code that only sees a sync's printed output
ALREADY_RUNNING_PHRASE = "a sync of this source is already running"

# error_type of a source that was not synced because a sync of it was already running
ALREADY_RUNNING_ERROR_TYPE = "already_running"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# Lock descriptors this process holds. A forked child shares them, and would keep a lock alive
# after its sync ended, so it closes them at once (closing does not unlock the parent's).
_held: set[int] = set()


def _close_in_forked_child() -> None:
    for fd in list(_held):
        try:
            os.close(fd)
        except OSError:
            pass
    _held.clear()


_register_at_fork = getattr(os, "register_at_fork", None)  # not on Windows, which cannot fork
if _register_at_fork is not None:
    _register_at_fork(after_in_child=_close_in_forked_child)


def _try_lock(fd: int) -> bool:
    """True when *fd* is now locked, False when someone else holds it; other errors raise."""
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK):
                return False
            raise
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fd: int) -> None:
    """Release the lock on *fd* (closing would too; Windows may do that later)."""
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _open_lock_file(path: Path) -> int:
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT | _NOFOLLOW, 0o666)
    except PermissionError:
        # made by another user of the project (a sync run with sudo): reading is enough to lock
        return os.open(path, os.O_RDONLY | _NOFOLLOW)


def _write_holder(path: Path) -> None:
    """Note who holds the lock, for the message of a refused sync (best effort)."""
    holder = {"pid": os.getpid(), "started_at": datetime.now(tz=timezone.utc).isoformat()}
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, 0o666)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(holder, handle)
    except OSError as exc:
        logger.debug("source_sync_holder_not_written", error_type=type(exc).__name__)


def _already_running_message(source_name: str, holder_path: Path) -> str:
    who = ""
    try:
        holder = json.loads(holder_path.read_text(encoding="utf-8"))
        who = f" (process {int(holder['pid'])}, started {holder['started_at']})"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return (
        f"Source '{source_name}' was not synced: {ALREADY_RUNNING_PHRASE}{who}. "
        "Nothing was loaded or changed. Run it again when that sync has finished. If that process "
        "is stuck, ending it releases the source."
    )


@contextmanager
def source_sync_lock(project_root: Path, source_name: str) -> Iterator[str | None]:
    """Hold the sync lock of *source_name* for the block, without waiting for it.

    Yields None when the source may sync (the lock is held, or could not be used at all), or the
    message saying why it must not: another sync of it, in this process or another, holds the lock.
    """
    fd: int | None = None
    holder_path: Path | None = None
    refusal: str | None = None
    try:
        try:
            lock_dir = Path(project_root) / ".dango" / "state" / "sync_locks"
            lock_dir.mkdir(parents=True, exist_ok=True)
            lock_path = contained_child(lock_dir, f"source_{source_name}.lock", "source name")
            holder_path = lock_path.with_suffix(".holder.json")
            fd = _open_lock_file(lock_path)
            _held.add(fd)
            if _try_lock(fd):
                _write_holder(holder_path)
            else:
                refusal = _already_running_message(source_name, holder_path)
        except (OSError, ValueError) as exc:
            logger.warning(
                "source_sync_lock_unavailable", source=source_name, error_type=type(exc).__name__
            )
        yield refusal
    finally:
        if fd is not None and fd in _held:  # not in a forked child, which closed it already
            _held.discard(fd)
            if refusal is None:
                _unlock(fd)
            os.close(fd)
