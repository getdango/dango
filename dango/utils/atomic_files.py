"""dango/utils/atomic_files.py

Replace a file in one step: a kill, a crash or a full disk leaves the old file or the new one, never an empty or half-written file.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import time
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

_DISK_FULL = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}

# Windows only. Microsoft Defender, the Search indexer or Dango's own web server reading the
# file can hold it open for a moment, and os.replace then fails with PermissionError. Trying
# again a little later works (pip and git do the same). This handles that platform behaviour;
# it is not a limit on any workflow. The waits add up to 0.75 s, then the error is raised.
_IS_WINDOWS = os.name == "nt"
_WINDOWS_REPLACE_ATTEMPTS = 5
_WINDOWS_REPLACE_FIRST_WAIT = 0.05  # seconds; doubles after each failed try: 0.05, 0.1, 0.2, 0.4


class DiskFullError(OSError):
    """There was no free disk space (or quota) to save a file; the previous file is unchanged."""

    def __str__(self) -> str:
        return str(self.strerror)


def write_text_atomic(path: Path | str, text: str, *, allow_read_only: bool = False) -> None:
    """Replace *path* with *text*: UTF-8, ``\\n`` written as is. See :func:`write_bytes_atomic`."""
    _replace(path, text, allow_read_only)


def write_bytes_atomic(path: Path | str, data: bytes, *, allow_read_only: bool = False) -> None:
    """Replace *path* with *data* so that no reader ever sees a partly written file.

    The data goes to a new file next to *path* (same folder, so the final rename stays on one
    drive), is flushed and fsynced, and then replaces *path* with ``os.replace``, which also
    overwrites on Windows. A failure at any step leaves the previous file as it was and removes
    the temporary file. A symlink is followed, so its target is replaced and the link stays.

    An existing file keeps its permission bits. A new file gets the same mode ``open(path, "w")``
    would give it. A file that is read-only for this user is not replaced: ``PermissionError``,
    as writing to it in place would raise (``os.replace`` alone would get round the flag).
    ``allow_read_only=True`` replaces it anyway and leaves it writable by its owner, for a caller
    that always did so (``config/loader.py``); on Windows, where ``os.replace`` cannot replace a
    read-only file, the flag is cleared just before the swap and put back if the swap fails.

    Raises:
        DiskFullError: The disk or quota is full (an ``OSError``, with a plain message).
        OSError: The folder is missing or not writable, the file is read-only, or the
            replacement failed (on Windows, for example, another program holds the file open).
    """
    _replace(path, data, allow_read_only)


def _replace(path: Path | str, content: str | bytes, allow_read_only: bool) -> None:
    target = Path(os.path.realpath(path))
    try:
        mode: int | None = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = None
    if mode is not None and not allow_read_only and not os.access(target, os.W_OK):
        raise PermissionError(errno.EACCES, "The file is read-only", str(target))

    # "<name>.<random>.tmp": a copy a hard kill leaves behind still matches the ignore patterns
    # `dango init` and `dango start` write for sensitive files (".env*.tmp", ".dango/metabase.yml*")
    temporary = target.parent / f"{target.name}.{uuid4().hex}.tmp"
    try:
        # "x": a new file only; the umask applies, as for open(path, "w")
        text = isinstance(content, str)
        handle: IO[Any] = (
            open(temporary, "x", encoding="utf-8", newline="\n") if text else open(temporary, "xb")
        )
        with handle:
            if mode is not None:
                # allow_read_only: the new file is writable by its owner, as config/loader.py's
                # own temporary file always made it
                os.chmod(temporary, mode | (stat.S_IWUSR if allow_read_only else 0))
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if _IS_WINDOWS and allow_read_only and mode is not None and not mode & stat.S_IWRITE:
            _replace_read_only_on_windows(temporary, target, mode)
        else:
            move_into_place(temporary, target)
    except BaseException as exc:
        temporary.unlink(missing_ok=True)
        if isinstance(exc, OSError) and exc.errno in _DISK_FULL:
            raise DiskFullError(
                exc.errno,
                f"There is not enough free disk space to save {target}. The previous version "
                "of the file is unchanged. Free some space and try again.",
                str(target),
            ) from exc
        raise


def _replace_read_only_on_windows(temporary: Path, target: Path, mode: int) -> None:
    """``allow_read_only`` on Windows: ``os.replace`` cannot replace a file marked read-only.

    The read-only flag of *target* is cleared just before the swap (the new file is already
    complete and writable by its owner, as documented). If the swap fails, the flag is put back,
    so the old file stays exactly as it was; the caller removes the temporary file.
    """
    os.chmod(target, mode | stat.S_IWRITE)
    try:
        move_into_place(temporary, target)
    except BaseException:
        with contextlib.suppress(OSError):  # the swap's own error is the one to report
            os.chmod(target, mode)
        raise


def move_into_place(temporary: Path, target: Path) -> None:
    """``os.replace``, tried again on Windows while another program holds *target* open.

    Also used by ``private_files.write_private_text``. Raises the last ``PermissionError``
    when the file stays held (Windows) or at once (other platforms).
    """
    wait = _WINDOWS_REPLACE_FIRST_WAIT
    for attempt in range(1, _WINDOWS_REPLACE_ATTEMPTS + 1):
        try:
            os.replace(temporary, target)
            return
        except PermissionError:
            if not _IS_WINDOWS or attempt == _WINDOWS_REPLACE_ATTEMPTS:
                raise
        time.sleep(wait)
        wait *= 2


def is_blank_file(path: Path) -> bool:
    """True when *path* is a file that holds nothing but whitespace.

    A generated file left like this by an interrupted write in an earlier version is damaged,
    not edited by the user: callers write it again instead of keeping it. False when the file
    is missing or cannot be read.
    """
    try:
        return path.is_file() and not path.read_bytes().strip()
    except OSError:
        return False
