"""dango/platform/cloud/restore_rename.py

Mount-table checks for what a server restore moves and later deletes, and the command that
moves a directory by rename only, never by copying.

``mv`` is not used: when rename(2) fails with ``EXDEV`` (across filesystems, or across two
mounts of one filesystem, which share a device number) it copies and then deletes, and an
interruption or a partial failure leaves the directory half-moved.

A rename also carries along whatever is mounted inside the directory, and the restore later
deletes the directory it moved, so with a mount table argument the move is refused when
anything is mounted inside the source, or when the table cannot be read.  Deleting a restore
leftover is refused the same way, also for a mount on the leftover itself: ``rm -rf`` goes
through a mount and empties its source.  (A host without the table file at all that is not
Linux has no such table to read; servers are always Linux.)

The programs run on the server's ``python3`` as
``python3 -I -c PROGRAM SOURCE DESTINATION [MOUNT_TABLE]`` (rename) and
``python3 -I -c PROGRAM MOUNT_TABLE PATH`` (may *PATH* be deleted?); any failure prints one
line and changes nothing.  Both are built from the source of the functions below, so each
function uses only its own arguments and the modules the preamble imports, and quotes any
annotation that Python would otherwise evaluate on the server.
"""

import inspect
import json
import os
import re
import shlex
import sys

SAME_FILESYSTEM_ERROR = (
    "restore refused: the project directory and the restore holding area are on different "
    "filesystems or mounts, so the old directory cannot be moved aside by a rename"
)
#: The mount table of the process doing the move or delete; mount points are its fifth field,
#: with space, tab, newline and backslash written as octal escapes.
MOUNT_TABLE = "/proc/self/mountinfo"
#: Starts the line the delete check prints when a path must be left in place.
KEPT_MARKER = "DANGO-LEFTOVER-KEPT "


def mount_points(table: str) -> "list[bytes] | None":
    """Decoded mount points listed in *table*, or None if it cannot be read or parsed."""
    try:
        with open(table, "rb") as handle:
            points = [line.split(b" ")[4] for line in handle.read().split(b"\n") if line]
        decoded = [
            re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), point)
            for point in points
        ]
    except FileNotFoundError:
        return None if sys.platform.startswith("linux") else []
    except (OSError, IndexError, ValueError):
        return None
    return decoded or None


def kept_reason(path: str, table: str) -> "str | None":
    """Why *path* must not be deleted, or None if nothing is mounted at or below it."""
    points = mount_points(table)
    if points is None:
        return f"the mount table {table} cannot be read"
    path = path.rstrip("/") or "/"
    # Links in the parent are resolved as in the mount table; deleting a link removes only it.
    top = os.fsencode(os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path)))
    inside = {point for point in points if point == top or point.startswith(top + b"/")}
    if inside:
        # ascii(): one line, safe on any console, whatever bytes the names hold.
        names = ", ".join(sorted(ascii(os.fsdecode(point)) for point in inside))
        return f"something is mounted at or inside it: {names}"
    return None


_PREAMBLE = "import errno, os, re, sys\n"

_RENAME_MAIN = r"""src, dst = sys.argv[1], sys.argv[2]
table = sys.argv[3] if len(sys.argv) > 3 else None
if table:
    # Mount points are real paths, so links in the parent are resolved.  The last name is not:
    # a symlinked source moves only the link, and no mount point lies below a link.
    top = os.fsencode(os.path.join(os.path.realpath(os.path.dirname(src)), os.path.basename(src)))
    points = mount_points(table)
    if points is None:
        sys.exit(f"restore refused: the mount table {table} cannot be read, so {src} is not moved")
    for point in points:
        if point.startswith(top + b"/"):
            sys.exit(
                f"restore refused: something is mounted inside {src}; "
                "unmount it and run the restore again"
            )
try:
    os.rename(src, dst)
except OSError as exc:
    if exc.errno == errno.EXDEV:
        sys.exit(EXDEV_MESSAGE)
    sys.exit(f"restore: cannot rename {src} to {dst}: {exc.strerror}")
""".replace("EXDEV_MESSAGE", json.dumps(SAME_FILESYSTEM_ERROR))

_PROGRAM = _PREAMBLE + inspect.getsource(mount_points) + _RENAME_MAIN

_CHECK_MAIN = r"""table, path = sys.argv[1], sys.argv[2]
reason = kept_reason(path, table)
if reason:
    sys.exit(f"KEPT_MARKER{path}: {reason}")
""".replace("KEPT_MARKER", KEPT_MARKER)

# ``find -exec`` replaces a pair of braces anywhere in an argument: this text must have none.
_CHECK_PROGRAM = (
    _PREAMBLE + inspect.getsource(mount_points) + inspect.getsource(kept_reason) + _CHECK_MAIN
)

#: Shell words running the program; append the quoted source and destination, and
#: :data:`MOUNT_TABLE` to refuse a source with a mount inside.  A symlinked source is renamed
#: as a link, never followed.
RENAME_COMMAND = f"python3 -I -c {shlex.quote(_PROGRAM)}"


def leftover_check_cmd(path_word: str) -> str:
    """Shell command that succeeds only if the restore leftover *path_word* may be deleted.

    *path_word* is a shell-quoted path (or ``find``'s placeholder).  Otherwise it prints one
    :data:`KEPT_MARKER` line to stderr and fails; any other failure also means "keep".
    """
    program = shlex.quote(_CHECK_PROGRAM)
    return f"python3 -I -c {program} {shlex.quote(MOUNT_TABLE)} {path_word}"
