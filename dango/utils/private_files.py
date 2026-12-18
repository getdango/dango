"""dango/utils/private_files.py

Apply an owner-only mode to an open file without requiring a POSIX-only API, write a private file atomically, and keep a private copy of one that is about to be replaced.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from dango.utils.atomic_files import move_into_place


def apply_private_mode(fd: int, mode: int) -> None:
    """Set *mode* on the open file *fd* where the platform supports it.

    ``os.fchmod`` is applied exactly as before wherever it exists, and a real
    ``OSError`` from it propagates. Before Python 3.13 Windows has no
    ``os.fchmod`` and this function does nothing; on 3.13+ it exists there but
    only controls the read-only flag. Either way POSIX mode bits are not
    enforced on Windows, so the file is not protected by its mode: any
    protection comes from the ACLs it inherits from its directory, which may
    come from outside the user profile. This helper adds no protection there.
    """
    fchmod = getattr(os, "fchmod", None)
    if fchmod is not None:
        fchmod(fd, mode)


def write_private_text(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` atomically, readable by the owner only where modes apply.

    The text goes to a new file in the same folder (created ``0o600`` and never visible under
    another name once complete), is flushed and fsynced, and then replaces ``path`` with
    ``os.replace``: a failure at any step leaves the previous file untouched and removes the
    temporary one. On Windows the swap is tried again for a moment while another program holds
    ``path`` open (see :func:`dango.utils.atomic_files.move_into_place`). Because the replacement is a new file, an existing file with looser
    permissions ends up ``0o600``. UTF-8 with ``\\n`` line endings. On Windows POSIX mode bits
    are not enforced (see :func:`apply_private_mode`); the file keeps the ACLs inherited from
    its folder, and nothing raises because of that.

    Raises:
        OSError: The folder is missing or not writable, or the replacement failed.
    """
    # "<name>.<random>.tmp", e.g. ".dlt/secrets.toml.<random>.tmp": a hard kill can leave it
    # behind, and the ".dlt/*.tmp" ignore pattern keeps it out of git
    temporary = path.parent / f"{path.name}.{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    opened = False
    try:
        apply_private_mode(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            opened = True
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        move_into_place(temporary, path)  # tried again on Windows while the file is held open
    except BaseException:
        if not opened:
            os.close(fd)
        temporary.unlink(missing_ok=True)
        raise


def keep_private_copy(path: Path) -> Path | None:
    """Copy a non-empty file to ``backups/ssh-keys/<time>/`` beside it before it is replaced.

    The copy is created ``0o600`` where modes apply; on Windows it keeps the ACLs inherited from
    the folder. A ``.gitignore`` there keeps every copy out of version control. Returns the copy,
    or ``None`` when there is nothing to keep (no file, or an empty one).

    Raises:
        OSError: The file could not be read or the copy could not be written.
    """
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    if not data:
        return None

    base = path.parent / "backups" / "ssh-keys"
    base.mkdir(parents=True, exist_ok=True)
    (base / ".gitignore").write_text("*\n", encoding="utf-8", newline="\n")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder = base / f"{stamp}-{uuid4().hex[:8]}"
    folder.mkdir()
    copy = folder / path.name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(copy, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            apply_private_mode(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        copy.unlink(missing_ok=True)
        raise
    return copy
