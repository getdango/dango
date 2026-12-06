"""dango/utils/file_lock.py

A short exclusive lock for reading, changing and saving a file that more than one Dango process may change.

Level 0 module, standard library only. The lock is ``flock`` (POSIX) or ``msvcrt.locking``
(Windows) on a separate lock file, so the operating system drops it when the holder ends, however
it ends. The lock file is never deleted (a lock belongs to the file, a new file under the same
name would be a second lock). One thread may take the same lock again while it holds it (a save
inside a read-modify-write); other threads of the process wait like other processes do.

A lock that cannot be taken (the folder is read-only, or the holder does not let go within the
wait) is logged and the block runs without it: the caller's own write is still atomic, so the
worst case is the old behaviour (a later writer's copy wins), never a refused or hung command.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from dango.logging import get_logger

logger = get_logger(__name__)

#: How long a writer waits for another writer's short read-modify-write to finish.
DEFAULT_WAIT_SECONDS = 30.0
_POLL_SECONDS = 0.02


@dataclass
class _Entry:
    thread_lock: threading.RLock = field(default_factory=threading.RLock)
    depth: int = 0
    fd: int | None = None


_entries: dict[str, _Entry] = {}
_entries_guard = threading.Lock()


def _entry_for(lock_path: Path) -> _Entry:
    key = os.path.normcase(os.path.abspath(lock_path))
    with _entries_guard:
        entry = _entries.get(key)
        if entry is None:
            entry = _entries[key] = _Entry()
        return entry


def _try_lock(fd: int) -> bool:
    """True when *fd* is now locked, False when another process holds it; other errors raise."""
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
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _take(lock_path: Path, wait_seconds: float) -> int | None:
    """Open the lock file and lock it, waiting up to *wait_seconds*; None when not possible."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError as exc:
        logger.warning("file_lock_unavailable", error_type=type(exc).__name__)
        return None
    deadline = time.monotonic() + wait_seconds
    try:
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                logger.warning("file_lock_wait_expired", lock=lock_path.name)
                os.close(fd)
                return None
            time.sleep(_POLL_SECONDS)
    except OSError as exc:
        logger.warning("file_lock_unavailable", error_type=type(exc).__name__)
        os.close(fd)
        return None
    return fd


@contextmanager
def exclusive_file_lock(
    lock_path: Path, wait_seconds: float = DEFAULT_WAIT_SECONDS
) -> Iterator[bool]:
    """Hold the lock on *lock_path* for the block. Yields True when it is held, False when the
    block runs without it (see the module text)."""
    entry = _entry_for(lock_path)
    if not entry.thread_lock.acquire(timeout=wait_seconds):
        logger.warning("file_lock_wait_expired", lock=lock_path.name)
        yield False
        return
    try:
        if entry.depth == 0:
            entry.fd = _take(lock_path, wait_seconds)
        entry.depth += 1
        try:
            yield entry.fd is not None
        finally:
            entry.depth -= 1
            if entry.depth == 0 and entry.fd is not None:
                _unlock(entry.fd)
                os.close(entry.fd)
                entry.fd = None
    finally:
        entry.thread_lock.release()
