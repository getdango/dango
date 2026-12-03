"""dango/platform/cloud/restore_rename.py

The command a server restore uses to move a directory by rename only, never by copying.

``mv`` is not used: when rename(2) fails with ``EXDEV`` (across filesystems, or across two
mounts of one filesystem, which share a device number) it copies and then deletes, and an
interruption or a partial failure leaves the directory half-moved.

A rename also carries along whatever is mounted inside the directory, and the restore later
deletes the directory it moved, so with a mount table argument the move is refused when
anything is mounted inside the source, or when the table cannot be read.  (A host without
the file at all that is not Linux has no such table to read; servers are always Linux.)

The program runs on the server's ``python3`` as
``python3 -I -c PROGRAM SOURCE DESTINATION [MOUNT_TABLE]``; any failure prints one line and
changes nothing.
"""

from __future__ import annotations

import json
import shlex

SAME_FILESYSTEM_ERROR = (
    "restore refused: the project directory and the restore holding area are on different "
    "filesystems or mounts, so the old directory cannot be moved aside by a rename"
)
#: The mount table of the process doing the move; mount points are its fifth field, with
#: space, tab, newline and backslash written as octal escapes.
MOUNT_TABLE = "/proc/self/mountinfo"

_PROGRAM = r"""import errno, os, re, sys
src, dst = sys.argv[1], sys.argv[2]
table = sys.argv[3] if len(sys.argv) > 3 else None
# A symlinked source moves only the link, so nothing mounted under its target goes with it.
if table and not os.path.islink(src):
    # Mount points are real paths: resolve any link in the parent before comparing.
    top = os.fsencode(os.path.join(os.path.realpath(os.path.dirname(src)), os.path.basename(src)))
    unreadable = f"restore refused: the mount table {table} cannot be read, so {src} is not moved"
    try:
        with open(table, "rb") as handle:
            points = [line.split(b" ")[4] for line in handle.read().split(b"\n") if line]
        if not points:
            sys.exit(unreadable)
    except FileNotFoundError:
        if sys.platform.startswith("linux"):
            sys.exit(unreadable)
        points = []
    except (OSError, IndexError):
        sys.exit(unreadable)
    for point in points:
        point = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), point)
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

#: Shell words running the program; append the quoted source and destination, and
#: :data:`MOUNT_TABLE` to refuse a source with a mount inside.  A symlinked source is renamed
#: as a link, never followed.
RENAME_COMMAND = f"python3 -I -c {shlex.quote(_PROGRAM)}"
