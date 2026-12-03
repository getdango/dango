"""dango/platform/cloud/restore_rename.py

The command a server restore uses to move a directory by rename only, never by copying.

``mv`` is not used: when rename(2) fails with ``EXDEV`` (across filesystems, or across two
mounts of one filesystem, which share a device number) it copies and then deletes, and an
interruption or a partial failure leaves the directory half-moved.  The program runs on the
server's ``python3`` as ``python3 -I -c PROGRAM SOURCE DESTINATION``; any failure prints one
line and changes nothing.
"""

from __future__ import annotations

import json
import shlex

SAME_FILESYSTEM_ERROR = (
    "restore refused: the project directory and the restore holding area are on different "
    "filesystems or mounts, so the old directory cannot be moved aside by a rename"
)

_PROGRAM = """import errno, os, sys
src, dst = sys.argv[1], sys.argv[2]
try:
    os.rename(src, dst)
except OSError as exc:
    if exc.errno == errno.EXDEV:
        sys.exit(EXDEV_MESSAGE)
    sys.exit(f"restore: cannot rename {src} to {dst}: {exc.strerror}")
""".replace("EXDEV_MESSAGE", json.dumps(SAME_FILESYSTEM_ERROR))

#: Shell words running the program; append the quoted source and destination.  A symlinked
#: source is renamed as a link, never followed.
RENAME_COMMAND = f"python3 -I -c {shlex.quote(_PROGRAM)}"
