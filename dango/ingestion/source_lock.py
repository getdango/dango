"""dango/ingestion/source_lock.py

One sync of a source at a time: an OS file lock held while the source loads.

The lock is ``flock`` (POSIX) or ``msvcrt.locking`` (Windows) on
``.dango/state/sync_locks/source_<name>.lock``. The operating system drops it when the holding
process ends, however it ends, so a dead sync never blocks the next one. The lock files are never
unlinked: a lock is on the file itself, and a new file under the same name would be a second lock.
Only a lock that someone else holds refuses; a lock that cannot be made or taken for any other
reason is logged and the sync runs. A local restore holds the lock of every source while it runs
(``every_source_sync_lock``), so it never overlaps a sync.

Sources that share a dlt pipeline name share one pipeline folder (saved positions, waiting packages),
so a sync of one also holds a pipeline lock (``pipeline_sync_lock``; the file is named by a digest
of the case-folded name, ``pipeline_lock_name()``), taken inside the source lock (V4-2). A sync of
another source on that pipeline WAITS for it (up to the run's ``max_lock_wait``, polling, holding
only its own source lock) and is refused only when the wait runs out. No order can deadlock: the
pipeline lock is the only one that waits, it is always taken after the source lock, and its holder
never waits for a source lock (source locks never wait; ``DbtLock`` is taken after both, and no
holder of ``DbtLock`` takes a source or pipeline lock). A restore needs no pipeline lock, since
every sync holds its source lock first.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from dango.logging import get_logger
from dango.utils.safe_names import contained_child

logger = get_logger(__name__)

# The words of the refusal text that name this cause, for code that only sees a sync's printed output
ALREADY_RUNNING_PHRASE = "a sync of this source is already running"

# error_type of a source that was not synced because its lock was held (a sync or a restore)
ALREADY_RUNNING_ERROR_TYPE = "already_running"
_SYNC, _RESTORE = "sync", "restore"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# How often a sync waiting for a pipeline lock tries it again
_WAIT_POLL_SECONDS = 0.5


class LockWaitInterrupted(KeyboardInterrupt):
    """Ctrl+C (or a stop turned into one) while a sync waited for a pipeline lock: nothing ran."""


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


def _open_in(target: Path | str, flags: int, dir_fd: int | None) -> int:
    """``os.open`` (mode 0o666), inside the folder *dir_fd* when there is one.

    Only root on POSIX has a *dir_fd* (``_open_lock_dir``). Windows has none, and its ``os.open``
    takes no ``dir_fd``, so it opens *target* as given.
    """
    if sys.platform == "win32":
        return os.open(target, flags, 0o666)
    return os.open(target, flags, 0o666, dir_fd=dir_fd)


def _open_lock_file(path: Path, dir_fd: int | None = None) -> int:
    """Open (and make) the lock file, inside the folder *dir_fd* when there is one."""
    target = path if dir_fd is None else path.name
    try:
        return _open_in(target, os.O_RDWR | os.O_CREAT | _NOFOLLOW, dir_fd)
    except PermissionError:
        # made by another user of the project (a sync run with sudo): reading is enough to lock
        return _open_in(target, os.O_RDONLY | _NOFOLLOW, dir_fd)


def _open_lock_dir(lock_dir: Path) -> int | None:
    """Run as root, the lock folder opened without following a link; None for anyone else.

    Root hands over only what it made inside this folder. If the folder is a link (the project's
    owner can make it one, pointing anywhere), nothing is handed over.
    """
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0 or os.open not in os.supports_dir_fd:
        return None
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
    try:
        return os.open(lock_dir, flags)
    except OSError:
        return None


def _give_to_project_user(fd: int, state_dir: Path) -> None:
    """Hand what root made for a lock to the owner of ``.dango/state``.

    A lock folder or file left to root keeps the server's service user from locking its syncs.
    Call it only for a folder from ``_open_lock_dir`` and a file opened inside that folder.
    Best effort: never a reason not to lock.
    """
    fchown = getattr(os, "fchown", None)
    if fchown is None:
        return
    try:
        owner, made = os.stat(state_dir), os.fstat(fd)
        # one link only: never hand over a file that also lives somewhere else
        single = stat.S_ISDIR(made.st_mode) or made.st_nlink == 1
        if made.st_uid == 0 and owner.st_uid != 0 and single:
            fchown(fd, owner.st_uid, owner.st_gid)
    except OSError as exc:
        logger.debug("source_sync_lock_owner_not_set", error_type=type(exc).__name__)


def _write_holder(
    path: Path, operation: str, dir_fd: int | None = None, source: str | None = None
) -> None:
    """Note who holds the lock, for the message of whoever is refused (best effort)."""
    started = datetime.now(tz=timezone.utc).isoformat()
    holder = {"pid": os.getpid(), "started_at": started, "operation": operation, "source": source}
    try:
        target = path if dir_fd is None else path.name
        fd = _open_in(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW, dir_fd)
        if dir_fd is not None:
            _give_to_project_user(fd, path.parent.parent)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(holder, handle)
    except OSError as exc:
        logger.debug("source_sync_holder_not_written", error_type=type(exc).__name__)


# A holder note is a few dozen bytes; more than this is not one (never read a huge or endless file)
_HOLDER_MAX_BYTES = 4096


def _holder_record(holder_path: Path) -> dict[str, object]:
    """The holder note as written, or {} when it cannot be read as one.

    Opened without following a link and without waiting (a FIFO), and only a regular file of at
    most ``_HOLDER_MAX_BYTES`` is read: the refusal message must never hang on a hand-made file.
    """
    flags = os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(holder_path, flags)
    except OSError:
        return {}
    try:
        found = os.fstat(fd)
        if not stat.S_ISREG(found.st_mode) or found.st_size > _HOLDER_MAX_BYTES:
            return {}
        record = json.loads(os.read(fd, _HOLDER_MAX_BYTES + 1).decode("utf-8"))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}
    finally:
        os.close(fd)


def _holder(holder_path: Path) -> tuple[str, str]:
    """(operation, " (process N, started T)") of the lock's holder, as far as it can be read."""
    holder = _holder_record(holder_path)
    operation = str(holder.get("operation", _SYNC))
    pid, started = holder.get("pid"), holder.get("started_at")
    if type(pid) is not int or not isinstance(started, str):
        return operation, ""
    return operation, f" (process {pid}, started {started})"


def _already_running_message(source_name: str, holder_path: Path) -> str:
    operation, who = _holder(holder_path)
    running = ALREADY_RUNNING_PHRASE
    if operation == _RESTORE:
        running = "a restore of this project is running"
    return (
        f"Source '{source_name}' was not synced: {running}{who}. "
        "Nothing was loaded or changed. Run it again when that has finished. If that process "
        "is stuck, ending it releases the source."
    )


def _restore_refused_message(source_name: str, holder_path: Path) -> str:
    operation, who = _holder(holder_path)
    running = f"A sync of '{source_name}' is running{who}"
    if operation == _RESTORE:
        running = f"Another restore of this project is running{who}"
    return (
        f"{running}. Wait for it to finish (or stop that process), then run the restore again. "
        "Nothing was restored."
    )


def pipeline_lock_name(pipeline_name: str) -> str:
    """The lock file of *pipeline_name*: ``pipeline_<readable part>-<digest>.lock``.

    The digest is of the name case-folded and in Unicode NFC, so every spelling that is one folder
    on macOS or Windows (letter case, NFC/NFD) is one lock (on Linux some are two folders: they
    then wait for each other, never miss each other). A digest keeps the file name short for any
    pipeline name and free of characters a file name cannot hold; the readable part only helps a
    person find the file.
    """
    key = unicodedata.normalize("NFC", unicodedata.normalize("NFC", pipeline_name).casefold())
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    readable = re.sub(r"[^a-z0-9_]", "_", key)[:40]
    return f"pipeline_{readable}-{digest}.lock"


def _seconds(value: float) -> str:
    return f"{value:g} second" + ("" if value == 1 else "s")


def _pipeline_busy_message(
    source_name: str, pipeline_name: str, holder_path: Path, waited: float
) -> str:
    _, who = _holder(holder_path)
    holder = _holder_record(holder_path).get("source")
    other = f"source '{holder}'" if isinstance(holder, str) and holder else "another source"
    running = f"is running{who}"
    if waited > 0:
        running = f"was still running{who} after waiting {_seconds(waited)}"
    return (
        f"Source '{source_name}' was not synced: a sync of {other}, which uses the same dlt "
        f"pipeline '{pipeline_name}', {running}. Nothing was loaded or changed. Sources that share "
        "a pipeline sync one at a time: run it again when that sync has finished, or put them in "
        "one schedule, which syncs its sources one after another. If that process is stuck, "
        "ending it releases the pipeline."
    )


def _pipeline_waiting_message(
    source_name: str, pipeline_name: str, holder_path: Path, wait: float
) -> str:
    _, who = _holder(holder_path)
    holder = _holder_record(holder_path).get("source")
    other = f"source '{holder}'" if isinstance(holder, str) and holder else "another source"
    return (
        f"Waiting for the sync of {other}{who} to finish before syncing '{source_name}': they "
        f"use the same dlt pipeline '{pipeline_name}' (waiting up to {_seconds(wait)})."
    )


@contextmanager
def source_sync_lock(
    project_root: Path, source_name: str, operation: str = _SYNC
) -> Iterator[str | None]:
    """Hold the sync lock of *source_name* for the block, without waiting for it.

    Yields None when the caller may go on (the lock is held, or could not be used at all), or the
    message saying why it must not: someone else, in this process or another, holds the lock.
    *operation* is what the caller is doing: a sync, or a restore (``every_source_sync_lock``).
    """
    message = _already_running_message if operation == _SYNC else _restore_refused_message
    with _file_lock(
        project_root,
        (f"source_{source_name}.lock", "source name"),
        operation,
        source_name,
        lambda holder_path, _waited: message(source_name, holder_path),
    ) as refusal:
        yield refusal


@contextmanager
def pipeline_sync_lock(
    project_root: Path,
    source_name: str,
    pipeline_name: str | None,
    wait: float = 0,
    on_wait: Callable[[str], None] | None = None,
) -> Iterator[str | None]:
    """Hold the lock of dlt pipeline *pipeline_name* while *source_name* syncs.

    Take it inside the source's own lock, and only when that was not refused. When another sync
    holds it, wait up to *wait* seconds (``on_wait`` gets one line saying so), then yield None (go
    on) or the refusal, as ``source_sync_lock`` does. Ctrl+C while waiting raises
    ``LockWaitInterrupted`` (nothing was held or changed). A source without a dlt pipeline (None)
    locks nothing.
    """
    if pipeline_name is None:
        yield None
        return

    def waiting(holder_path: Path) -> None:
        """Say once that this sync waits, naming the holder."""
        if on_wait is not None:
            on_wait(_pipeline_waiting_message(source_name, pipeline_name, holder_path, wait))

    with _file_lock(
        project_root,
        (pipeline_lock_name(pipeline_name), "pipeline name"),
        _SYNC,
        source_name,
        lambda path, waited: _pipeline_busy_message(source_name, pipeline_name, path, waited),
        wait,
        waiting,
    ) as refusal:
        yield refusal


@contextmanager
def _file_lock(
    project_root: Path,
    lock_file: tuple[str, str],
    operation: str,
    source_name: str,
    refused: Callable[[Path, float], str],
    wait: float = 0,
    on_wait: Callable[[Path], None] | None = None,
) -> Iterator[str | None]:
    """Hold the lock file (name, what the name is) for the block, waiting up to *wait* seconds.

    Yields None when the caller may go on (the lock is held, or could not be used at all), or
    ``refused(holder_path, wait)``: someone else, in this process or another, still holds it.
    """
    fd: int | None = None
    dir_fd: int | None = None
    holder_path: Path | None = None
    refusal: str | None = None
    locked = False
    try:
        try:
            lock_dir = _lock_dir(project_root)
            lock_dir.mkdir(parents=True, exist_ok=True)
            dir_fd = _open_lock_dir(lock_dir)  # root only
            if dir_fd is not None:
                _give_to_project_user(dir_fd, lock_dir.parent)
            lock_path = contained_child(lock_dir, *lock_file)
            holder_path = lock_path.with_suffix(".holder.json")
            fd = _open_lock_file(lock_path, dir_fd)
            _held.add(fd)
            if dir_fd is not None:
                _give_to_project_user(fd, lock_dir.parent)
            locked = _try_lock(fd)
            if not locked and wait > 0:
                if on_wait is not None:
                    on_wait(holder_path)
                locked = _wait_for_lock(fd, wait)
            if locked:
                _write_holder(holder_path, operation, dir_fd, source_name)
            else:
                refusal = refused(holder_path, wait)
        except (OSError, ValueError) as exc:
            logger.warning(
                "source_sync_lock_unavailable",
                source=source_name,
                lock=lock_file[1],
                error_type=type(exc).__name__,
            )
        if dir_fd is not None:  # only the hand-over needed it
            os.close(dir_fd)
            dir_fd = None
        yield refusal
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
        if fd is not None and fd in _held:  # not in a forked child, which closed it already
            _held.discard(fd)
            if locked and operation == _RESTORE and holder_path is not None:
                # while still locked: the next sync must not be told that a restore is running
                with suppress(OSError):
                    holder_path.unlink(missing_ok=True)
            if refusal is None:
                _unlock(fd)
            os.close(fd)


def _wait_for_lock(fd: int, wait: float) -> bool:
    """Try the lock of *fd* again every ``_WAIT_POLL_SECONDS`` for *wait* seconds; True once held.

    Holds nothing else of its own meanwhile. Ctrl+C (or SIGTERM turned into it) while waiting
    raises ``LockWaitInterrupted``.
    """
    deadline = time.monotonic() + wait
    try:
        while (left := deadline - time.monotonic()) > 0:
            time.sleep(min(_WAIT_POLL_SECONDS, left))
            if _try_lock(fd):
                return True
    except KeyboardInterrupt as exc:
        raise LockWaitInterrupted() from exc
    return _try_lock(fd)


def _lock_dir(project_root: Path) -> Path:
    return Path(project_root) / ".dango" / "state" / "sync_locks"


def _every_source_name(project_root: Path) -> list[str]:
    """Names in sources.yml, and of every lock file (a removed source may still be syncing)."""
    from dango.config.loader import ConfigLoader

    names: set[str] = set()
    try:
        names.update(
            source.name for source in ConfigLoader(project_root).load_sources_config().sources
        )
    except Exception as exc:  # an unreadable file must not stop a restore that would replace it
        logger.warning("restore_lock_sources_unreadable", error_type=type(exc).__name__)
    try:
        found = _lock_dir(project_root).glob("source_*.lock")
        names.update(path.name[len("source_") : -len(".lock")] for path in found)
    except OSError as exc:
        logger.warning("restore_lock_files_unreadable", error_type=type(exc).__name__)
    return sorted(names)


@contextmanager
def every_source_sync_lock(project_root: Path) -> Iterator[str | None]:
    """Hold the sync lock of every source of the project for a restore, without waiting.

    Yields None when all are held (or could not be used at all), or the message saying why the
    restore must not run; the caller then changes nothing. All are released after the block.
    """
    with ExitStack() as locks:
        taken: set[tuple[int, int]] = set()
        refusal: str | None = None
        for name in _every_source_name(project_root):
            try:
                found = os.stat(_lock_dir(project_root) / f"source_{name}.lock")
                # two spellings of a name are one file where case is ignored: lock it once
                if (found.st_dev, found.st_ino) in taken:
                    continue
            except (OSError, ValueError):
                pass
            refusal = locks.enter_context(source_sync_lock(project_root, name, _RESTORE))
            if refusal is not None:
                break
            with suppress(OSError, ValueError):
                made = os.stat(_lock_dir(project_root) / f"source_{name}.lock")
                taken.add((made.st_dev, made.st_ino))
        yield refusal
