"""dango/transformation/model_snapshot.py

The undo record of a model change: what a file held before this call wrote it, and what it wrote.
"""

from __future__ import annotations

from pathlib import Path

from dango.config.transaction import config_transaction
from dango.utils.atomic_files import write_bytes_atomic, write_text_atomic


class FileSnapshot:
    """Remembers prior bytes of files (None = absent) so a failed change can be undone.

    The write and the undo run under the config lock, so a parallel call's write never lands
    between the undo's check and its write back.
    """

    def __init__(self, project_root: Path) -> None:
        self._root = project_root
        self._prior: dict[Path, bytes | None] = {}
        self._written: dict[Path, bytes] = {}

    def write(self, path: Path, text: str) -> None:
        """Write *text* to path, noting what the file held before and what this call wrote.

        The written bytes are noted before the write, not read back after it: a failure once the
        file is replaced (a read refused by a virus scanner, Ctrl+C) is still undone, and a write
        that failed (the old file is intact) no longer matches the note, so the undo leaves it.
        """
        with config_transaction(self._root):
            if path not in self._prior:
                self._prior[path] = path.read_bytes() if path.exists() else None
            self._written[path] = text.encode("utf-8")  # write_text_atomic: UTF-8, \n as given
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, text)

    def restore(self) -> list[Path]:
        """Put back every file this call wrote (a file it did not write is never touched).

        A file no longer holding what this call wrote was changed by another call: it is left
        as it is, and returned.
        """
        left: list[Path] = []
        with config_transaction(self._root):
            for path, written in self._written.items():
                prior = self._prior.get(path)
                if (path.read_bytes() if path.exists() else None) != written:
                    left.append(path)
                elif prior is None:
                    path.unlink(missing_ok=True)
                else:
                    write_bytes_atomic(path, prior)
        return left
