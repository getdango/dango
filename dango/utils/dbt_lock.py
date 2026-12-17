"""dango/utils/dbt_lock.py

Prevents concurrent dbt runs from UI, CLI, and sync operations to avoid DuckDB locking conflicts and data corruption.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

import psutil

from dango.exceptions import DbtLockError
from dango.utils.process import pid_alive

logger = logging.getLogger(__name__)

# Platform-specific file locking
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class _OrphanedDbt(OSError):
    """A dbt run left behind by a holder that no longer exists is still running."""

    def __init__(self, pid: int) -> None:
        super().__init__(pid)
        self.pid = pid


def _hostname() -> str:
    try:
        import socket

        return socket.gethostname()
    except Exception:
        return "unknown"


def _text(value: Any, limit: int = 80) -> str:
    """A value from the holder info as short, single-line text for a message."""
    return " ".join(str(value).split())[:limit]


def _timeout_message(lock_info: dict[str, Any] | None, orphan_pid: int | None = None) -> str:
    """Say what holds the lock, from the holder info it wrote."""
    base = "Sync queue timeout."
    if orphan_pid is not None:
        return (
            f"{base} A dbt run (process {orphan_pid}) started by a Dango process that has "
            "stopped is still running. Wait for it to finish, or end that process, then try again."
        )
    if not lock_info:
        return f"{base} Another sync is still running."
    details = []
    if isinstance(lock_info.get("pid"), int):
        details.append(f"process {lock_info['pid']}")
    if lock_info.get("started_at"):
        details.append(f"since {_text(lock_info['started_at'])}")
    where = f" ({', '.join(details)})" if details else ""
    operation = _text(lock_info.get("operation") or "")
    if operation.startswith("load:"):
        return f"{base} Another sync is still running, loading '{operation[5:]}'{where}."
    source = _text(lock_info.get("source") or "unknown")
    return (
        f"{base} The warehouse is in use by '{operation or 'another operation'}' "
        f"(started by {source}){where}; wait for it to finish, then try again."
    )


class DbtLock:
    """
    File-based lock for dbt operations using fcntl.flock() on Unix.

    **Design note:** flock() locks inodes, not file paths. Stale locks are
    auto-released by the kernel when the holding process exits. Lock files are
    never unlinked — this prevents a race condition where unlink() + open("w")
    creates a new inode, allowing multiple processes to hold "the lock" on
    different inodes simultaneously (see S3-QG-I).

    Usage:
        with DbtLock(project_root, source="cli", operation="dbt run"):
            # Perform dbt operation
            pass

    Or:
        lock = DbtLock(project_root, source="ui", operation="dbt run stg_users")
        try:
            lock.acquire()
            # Perform operation
        finally:
            lock.release()
    """

    def __init__(
        self, project_root: Path, source: str = "unknown", operation: str = "dbt operation"
    ):
        """
        Initialize the lock.

        Args:
            project_root: Path to the project root directory
            source: Source of the lock (e.g., "ui", "cli", "sync")
            operation: Description of the operation being performed
        """
        # Set first: __del__ releases, and runs on an object whose __init__ raised below
        self._lock_file: IO[str] | None = None
        self._acquired = False
        self.project_root = Path(project_root)
        self.source = source
        self.operation = operation

        # Ensure state directory exists
        self.state_dir = self.project_root / ".dango" / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Lock file paths
        self.lock_file_path = self.state_dir / "dbt.lock"
        self.lock_info_path = self.state_dir / "dbt.lock.json"

    def _read_lock_info(self) -> dict[str, Any] | None:
        """Read lock information from the lock info file."""
        if not self.lock_info_path.exists():
            return None

        try:
            with open(self.lock_info_path, encoding="utf-8") as f:
                result: dict[str, Any] = json.load(f)
                return result
        except (OSError, json.JSONDecodeError):
            return None

    def _write_lock_info(self) -> None:
        """Write lock information to the lock info file."""
        hostname = _hostname()

        lock_info = {
            "pid": os.getpid(),
            "source": self.source,
            "operation": self.operation,
            "started_at": datetime.now(tz=timezone.utc).isoformat(),
            "hostname": hostname,
        }

        with open(self.lock_info_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(lock_info, f, indent=2)

    @staticmethod
    def _orphaned_dbt(info: dict[str, Any] | None) -> int | None:
        """The pid of the dbt run the previous holder left running, or None.

        The holder noted its dbt process (id and start time, see ``dbt_child``). It counts only
        while that same process still runs on this machine, and the holder is another process.
        """
        child = info.get("dbt_child") if info else None
        if not isinstance(info, dict) or not isinstance(child, dict):
            return None
        pid, created = child.get("pid"), child.get("create_time")
        if not isinstance(pid, int) or not isinstance(created, (int, float)):
            return None
        if pid == os.getpid() or info.get("pid") == os.getpid():
            return None  # this process's own child, or its own note
        if info.get("hostname") not in (None, _hostname()):
            return None
        try:
            process = psutil.Process(pid)
            same = abs(process.create_time() - created) < 1.0
            # psutil never reports a zombie on Windows, and lists an ended process while a
            # handle to it is open: pid_alive asks Windows itself
            alive = process.status() != psutil.STATUS_ZOMBIE and pid_alive(pid)
        except psutil.Error:
            return None
        return pid if same and alive else None

    def _cleanup_stale_lock(self) -> bool:
        """
        No-op: stale locks clean themselves up via kernel flock auto-release.

        Kept for API compatibility with acquire() call site.
        Returns False always (no cleanup performed).

        See also: startup.cleanup_stale_dbt_lock() for the proactive startup variant.
        """
        return False

    def acquire(self, timeout: float = 300) -> bool:
        """
        Acquire the lock.

        Args:
            timeout: Maximum time to wait for the lock (0 = don't wait).
                Retries every 3 seconds until timeout is reached.

        Returns:
            True if lock was acquired

        Raises:
            DbtLockError: If unable to acquire the lock
        """
        if self._acquired:
            return True

        import time

        deadline = time.monotonic() + timeout

        while True:
            # Try to clean up stale locks first
            self._cleanup_stale_lock()

            # Try to acquire the lock
            try:
                self._lock_file = open(self.lock_file_path, "w", encoding="utf-8", newline="\n")

                # Platform-specific locking
                if sys.platform == "win32":
                    # Windows: use msvcrt
                    msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    # Unix: use fcntl
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

                # A dbt run its holder left behind when it was killed still uses the warehouse
                orphan = self._orphaned_dbt(self._read_lock_info())
                if orphan is not None:
                    raise _OrphanedDbt(orphan)

                # Successfully acquired the lock
                self._write_lock_info()
                self._acquired = True
                return True

            except OSError as exc:
                # Lock is held by another process
                orphan_pid = exc.pid if isinstance(exc, _OrphanedDbt) else None
                if self._lock_file:
                    self._lock_file.close()
                    self._lock_file = None

                # Retry if we still have time
                if time.monotonic() < deadline:
                    lock_info = self._read_lock_info()
                    if orphan_pid is not None:
                        logger.info("Waiting for a dbt run left behind (PID %d)...", orphan_pid)
                    elif lock_info:
                        logger.info(
                            "Waiting for dbt lock... (held by PID %d)",
                            lock_info.get("pid", "unknown"),
                        )
                    else:
                        logger.info("Waiting for dbt lock...")
                    time.sleep(3)
                    continue

                lock_info = self._read_lock_info()
                message = _timeout_message(lock_info, orphan_pid)

                raise DbtLockError(message, lock_info=lock_info) from None

    def release(self) -> None:
        """Release the lock.

        Note: Lock files are intentionally NOT deleted. Deleting the file after
        acquiring the lock creates a race condition (S3-QG-I): if the file is
        unlinked while a process holds the lock, the next open() creates a new
        inode, allowing multiple processes to hold "the lock" on different
        inodes. The kernel auto-releases flock when the fd is closed or the
        process exits, so deletion is unnecessary and harmful.
        """
        if not self._acquired:
            return

        try:
            if self._lock_file:
                # Platform-specific unlocking
                if sys.platform == "win32":
                    # Windows: use msvcrt
                    try:
                        msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:  # noqa: BLE001
                        pass  # Lock may already be released
                else:
                    # Unix: use fcntl
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)

                self._lock_file.close()
                self._lock_file = None

            self._acquired = False
        except OSError:  # noqa: BLE001
            pass

    def __enter__(self) -> DbtLock:
        """Context manager entry."""
        self.acquire()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: Any
    ) -> None:
        """Context manager exit."""
        self.release()

    def __del__(self) -> None:
        """Cleanup on deletion."""
        self.release()


@contextmanager
def dbt_lock(
    project_root: Path,
    source: str = "unknown",
    operation: str = "dbt operation",
    timeout: float = 300,
) -> Generator[DbtLock, None, None]:
    """
    Context manager for dbt lock.

    Usage:
        with dbt_lock(project_root, source="cli", operation="dbt run"):
            # Perform dbt operation
            pass
    """
    lock = DbtLock(project_root, source=source, operation=operation)
    try:
        lock.acquire(timeout=timeout)
        yield lock
    finally:
        lock.release()
