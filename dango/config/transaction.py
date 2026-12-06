"""dango/config/transaction.py

The one way Dango changes a shared configuration file: ``sources.yml``, ``schedules.yml``,
``project.yml``, ``monitors.yml``, ``.dlt/config.toml``, ``.dlt/secrets.toml`` and the ``.env``
and ``secrets.toml`` templates a source setup writes.

Two commands, or two tool calls of one agent that runs them in parallel, may change these files
at the same moment. A read-modify-write that reads before the other command saved, and saves
after, undoes the other command's change. So:

- ``config_transaction(project_root)`` holds the project's configuration lock (see
  ``dango.utils.file_lock``: other processes and other threads wait, the same thread may nest).
  Read the file INSIDE it, decide from that read, and write before leaving it. Never wait for a
  prompt, a network call or another lock inside it.
- ``write_config_text`` writes a file inside a transaction, atomically, so a failed or
  interrupted write never leaves a half-written file and two writers never share a temp file.
  This is the single place that writes configuration text; a shared atomic-write helper plugs
  in here.

``tests/unit/test_config_writes_guard.py`` fails when a configuration write appears outside a
transaction without a stated reason. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from uuid import uuid4

from dango.config.comment_backup import keep_comment_copy
from dango.utils.file_lock import exclusive_file_lock
from dango.utils.private_files import apply_private_mode


@contextmanager
def _no_lock() -> Iterator[bool]:
    yield False


def config_transaction(project_root: Path) -> AbstractContextManager[bool]:
    """Hold the project's configuration lock (``.dango/state/config.lock``) for the block.

    A folder with no ``.dango`` folder is not a project: no other Dango command works on it and
    no lock file is created in it, so the block just runs (the context yields False).
    """
    root = Path(project_root)
    if not (root / ".dango").is_dir():
        return _no_lock()
    return exclusive_file_lock(root / ".dango" / "state" / "config.lock")


def write_config_text(
    project_root: Path,
    path: Path,
    text: str,
    *,
    private: bool = False,
    comment_copy: bool = True,
) -> None:
    """Write *text* to *path* atomically, inside a transaction.

    A file whose comments the new text would drop is copied first (``comment_copy``, see
    ``comment_backup``). ``private`` makes the file readable by its owner only (credentials).
    UTF-8, ``\\n`` line endings. Raises ``OSError`` or ``CommentCopyError``; the old file is
    left as it was.
    """
    with config_transaction(project_root):
        path.parent.mkdir(parents=True, exist_ok=True)
        if comment_copy:
            keep_comment_copy(path, text)
        if private:
            # named "<file>.<random>.tmp" so the `.env*.tmp` gitignore pattern covers a leftover
            temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            opened = False
            try:
                apply_private_mode(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    opened = True
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                temporary.replace(path)
            except BaseException:
                if not opened:
                    os.close(fd)
                temporary.unlink(missing_ok=True)
                raise
            return
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            os.replace(temporary, path)  # atomic, overwrites the destination (also on Windows)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
