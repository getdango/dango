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
  This is the single place that writes configuration text; it writes through
  ``dango.utils.atomic_files`` (follows a symlink, keeps the file's mode, refuses a read-only
  file) or, for credentials, ``dango.utils.private_files``.

``tests/unit/test_config_writes_guard.py`` fails when a configuration write appears outside a
transaction without a stated reason. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from dango.config.comment_backup import keep_comment_copy
from dango.utils.atomic_files import write_text_atomic
from dango.utils.file_lock import exclusive_file_lock
from dango.utils.private_files import write_private_text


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
    allow_read_only: bool = False,
    dropped_keys: list[str] | None = None,
) -> None:
    """Write *text* to *path* atomically, inside a transaction.

    A file whose comments the new text would drop is copied first (``comment_copy``, see
    ``comment_backup``), as is one whose settings ``dropped_keys`` names. ``private`` writes with ``write_private_text`` (owner-only, for
    credentials); otherwise ``write_text_atomic`` is used, which follows a symlink, keeps the
    file's mode and refuses a read-only file unless ``allow_read_only`` (only ``save_yaml``, which
    has always replaced one). UTF-8, ``\n`` line endings. Raises ``OSError`` or
    ``CommentCopyError``; the old file is left as it was.
    """
    with config_transaction(project_root):
        path.parent.mkdir(parents=True, exist_ok=True)
        if comment_copy:
            keep_comment_copy(path, text, dropped_keys=dropped_keys)
        if private:
            write_private_text(path, text)
        else:
            write_text_atomic(path, text, allow_read_only=allow_read_only)
