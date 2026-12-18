"""tests/factories/restore_stop_runs.py

A real project (dlt incremental append source, DuckDB warehouse), a backup of its older warehouse,
and a way to stop `dango backup restore` at any write it makes (exception, Ctrl+C or a hard kill).

Run as a script (``python -m tests.factories.restore_stop_runs PROJECT ARCHIVE N``) it restores and
dies (``hard_kill``) just before the N-th write: no ``except``, no ``finally``, as with SIGKILL.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt

from dango.cli.commands.local_backup import _restore_locked
from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.dlt_state_projects import FIXTURE_MODULE, entry, ids, write_sources
from tests.factories.failure_injection import hard_kill
from tests.factories.refresh_cursor_runs import events

NAME = "ev"
OLDER = 5
NEWER = 8
KILL_CODE = 137
REPO = Path(__file__).resolve().parents[2]
MARKER = ".dango/state/restore_incomplete.json"


def sync(project: Path, count: int) -> dict[str, Any]:
    """One real `run_source` of events 1..count (append, incremental on the id)."""

    @dlt.source(name=NAME)
    def _src() -> Any:
        yield events(count)

    config = DataSource(
        name=NAME, type=SourceType.DLT_NATIVE, dlt_native=DltNativeConfig(**FIXTURE_MODULE)
    )
    module = types.SimpleNamespace(make=_src)
    import importlib

    real_import = importlib.import_module

    def _import(name: str, *args: Any, **kwargs: Any) -> Any:
        return module if name == "fixture_module" else real_import(name, *args, **kwargs)

    with patch("dango.ingestion.dlt_runner.importlib.import_module", side_effect=_import):
        return DltPipelineRunner(project).run_source(config)


def rows(project: Path) -> Any:
    return ids(project, NAME)


def prepare(project: Path) -> Path:
    """Sync 1..OLDER, archive that warehouse (plus two other files), then sync 1..NEWER."""
    write_sources(project, entry(NAME))
    (project / "notebooks").mkdir()
    (project / "notebooks" / "a.py").write_text("older", encoding="utf-8")
    assert sync(project, OLDER)["status"] == "success"
    archive = project / "older.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for rel in (".dango/sources.yml", "data/warehouse.duckdb", "notebooks/a.py"):
            tar.add(project / rel, arcname=rel)
    (project / "notebooks" / "a.py").write_text("newer", encoding="utf-8")
    assert sync(project, NEWER)["status"] == "success"
    assert rows(project) == list(range(1, NEWER + 1))
    return archive


class Snapshot:
    """Copies of the directories a restore and a sync write, put back before each case."""

    def __init__(self, root: Path, *dirs: Path) -> None:
        self.copies = [(d, root / f"snapshot-{i}") for i, d in enumerate(dirs)]
        for live, kept in self.copies:
            shutil.copytree(live, kept, symlinks=True)

    def put_back(self) -> None:
        for live, kept in self.copies:
            shutil.rmtree(live)
            shutil.copytree(kept, live, symlinks=True)


def _path_of(target: Any) -> str:
    """The path of a write target: a path, or an open file."""
    return os.fspath(target.name if hasattr(target, "write") else target)


def _of_the_restore(project: Path, target: Any) -> bool:
    """A file of the project or of dlt's state (not a temporary file a library makes elsewhere)."""
    path = os.path.realpath(_path_of(target))
    return path.startswith(os.path.realpath(project) + os.sep) or ".dlt" in Path(path).parts


@contextmanager
def stop_at(project: Path, number: int, failure: type[BaseException] | None) -> Iterator[list[str]]:
    """Count the restore's writes (copy, rename, delete); stop just before the *number*-th.

    *failure* is raised there; None kills the process.  Yields the writes seen.  The safety backup
    is taken before the first file is touched and is not counted.
    """
    seen: list[str] = []
    counting = [False]

    def wrap(real: Any, label: str) -> Any:
        def write(*args: Any, **kwargs: Any) -> Any:
            target = args[0] if label == "delete" else args[1]
            if counting[0] and "dir_fd" not in kwargs and _of_the_restore(project, target):
                seen.append(f"{label} {os.path.basename(_path_of(target))}")
                if len(seen) == number:
                    counting[0] = failure is not None  # a later write may still fail the cleanup
                    if failure is None:
                        hard_kill(KILL_CODE)
                    raise failure(f"injected at {seen[-1]}")
            return real(*args, **kwargs)

        return write

    import dango.cli.commands.local_backup as local_backup

    real_extract = local_backup._extract_archive

    def extract(*args: Any, **kwargs: Any) -> Any:
        counting[0] = True
        try:
            return real_extract(*args, **kwargs)
        finally:
            counting[0] = False

    with (
        patch.object(local_backup, "_extract_archive", extract),
        patch("os.replace", wrap(os.replace, "rename")),
        patch("os.unlink", wrap(os.unlink, "delete")),
        patch("shutil.copyfileobj", wrap(shutil.copyfileobj, "copy")),
    ):
        yield seen


def restore(project: Path, archive: Path) -> BaseException | None:
    """The restore after its checks and lock; returns what it raised, if anything."""
    try:
        _restore_locked(project, archive, yes=True)
    except BaseException as exc:  # click.Abort, or the KeyboardInterrupt itself
        return exc
    return None


def killed_restore(project: Path, archive: Path, number: int) -> int:
    """Restore in a child process that is killed just before its *number*-th write."""
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    child = subprocess.run(
        [sys.executable, "-m", __spec__.name, str(project), str(archive), str(number)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert child.returncode in (0, KILL_CODE), child.stderr
    return child.returncode


if __name__ == "__main__":
    with stop_at(Path(sys.argv[1]), int(sys.argv[3]), None):
        restore(Path(sys.argv[1]), Path(sys.argv[2]))
