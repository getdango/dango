"""tests/unit/test_pipeline_sync_lock.py

V4-2: sources that share a dlt pipeline name share one pipeline folder (saved positions, waiting
packages). Two of them synced at the same time let the extract that finished last save the other's
stale cursor, so its next sync stored rows twice. One sync of a pipeline runs at a time now: a sync
of another source on it is refused like a second sync of the same source (nothing changed,
``already_running``), and a killed holder never blocks the next sync.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import pytest

import dango
from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from dango.ingestion.source_lock import ALREADY_RUNNING_PHRASE, pipeline_sync_lock
from tests.factories.failure_cases import QUIET_ENV
from tests.factories.shared_pipeline_child import sync_here, write_project
from tests.factories.sync_holder import syncing_elsewhere, wait_for

pytestmark = pytest.mark.unit

REPO_ROOT = Path(dango.__file__).resolve().parents[1]
LOCKS = (".dango", "state", "sync_locks")


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key, value in QUIET_ENV.items():
        monkeypatch.setenv(key, value)
    project = tmp_path / "proj"
    (project / ".dango").mkdir(parents=True)
    (project / "data").mkdir()
    return project


def _native(name: str, pipeline: str) -> DataSource:
    return DataSource(
        name=name,
        type=SourceType.DLT_NATIVE,
        dlt_native=DltNativeConfig(source_module="m", source_function="f", pipeline_name=pipeline),
    )


def _run(root: Path, *configs: DataSource) -> tuple[dict[str, Any], list[str]]:
    """`run_sync` of *configs* in this process with the load replaced; (summary, loaded names)."""
    loaded: list[str] = []

    def run_source(self: DltPipelineRunner, config: DataSource, *a: Any, **k: Any) -> Any:
        loaded.append(config.name)
        return {"status": "success", "source": config.name, "rows_loaded": 0}

    with (
        patch.object(DltPipelineRunner, "run_source", autospec=True, side_effect=run_source),
        patch("dango.transformation.generator.DbtModelGenerator", MagicMock()),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        summary = run_sync(root, list(configs), skip_dbt=True)
    return summary, loaded


def _refusal(summary: dict[str, Any]) -> str:
    assert summary["failed_count"] == 1
    failed = summary["failed_sources"][0]
    assert failed["error_type"] == "already_running"
    return " ".join(str(failed["error"]).split())


def _eventually_loads(root: Path, config: DataSource) -> list[str]:
    """Windows can take a moment to drop the locks of a process that was ended."""
    deadline = time.time() + 30
    summary, loaded = _run(root, config)
    while not loaded and time.time() < deadline:
        time.sleep(0.2)
        summary, loaded = _run(root, config)
    assert summary["failed_count"] == 0, summary["failed_sources"]
    return loaded


# --- real dlt, real DuckDB, two real processes ---------------------------------------------------


def _ids(root: Path, schema: str) -> list[int]:
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return sorted(r[0] for r in con.execute(f'SELECT id FROM "{schema}".log').fetchall())
    finally:
        con.close()


@pytest.mark.parametrize(
    ("pair", "layout", "end"),
    [
        ("native", "local", "finish"),
        ("mixed", "server", "finish"),
        ("mixed", "local", "kill"),
    ],
)
def test_a_sync_of_another_source_on_the_running_pipeline_is_refused_and_rows_stay_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: str, layout: str, end: str
) -> None:
    """The audit's race: before the fix `b` also reported success and stored ids 4-6 twice.

    *pair*: two `dlt_native` sources with ``pipeline_name: shared``, or the registry method's
    source named ``shared`` and a `dlt_native` one using that name. *layout*: the project's own
    ``.dlt/pipelines``, or the server's ``DLT_DATA_DIR=<project>/.dlt``. *end*: the first sync
    finishes, or is killed mid-extract (its lock must not block the next sync).
    """
    for key, value in QUIET_ENV.items():
        monkeypatch.setenv(key, value)
    root = tmp_path / "proj"
    a_kind, a_name = ("native", "a") if pair == "native" else ("dlt", "shared")
    write_project(root, (a_kind, a_name), ("native", "b"))
    if layout == "server":
        monkeypatch.setenv("DLT_DATA_DIR", str(root / ".dlt"))
    for kind, name in ((a_kind, a_name), ("native", "b")):
        assert sync_here(root, kind, name, 3)["success_sources"] == [name]

    gate = tmp_path / "gate"
    gate.mkdir()
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1"}
    child = subprocess.Popen(
        [sys.executable, "-m", "tests.factories.shared_pipeline_child"]
        + [str(root), a_kind, a_name, "6", str(gate)],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    try:
        wait_for(gate / "paused", child, timeout=180)
        refused = sync_here(root, "native", "b", 6)
        if end == "finish":
            (gate / "go").write_text("1", encoding="utf-8")
            out, _ = child.communicate(timeout=180)
            assert child.returncode == 0, out
        else:
            child.kill()
            child.wait(30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(30)

    text = _refusal(refused)
    assert f"a sync of source '{a_name}', which uses the same dlt pipeline 'shared'" in text
    assert f"(process {child.pid}," in text or sys.platform == "win32"
    assert "Nothing was loaded or changed" in text
    assert _ids(root, "raw_b") == [1, 2, 3]

    deadline = time.time() + 30
    summary = sync_here(root, "native", "b", 9)
    while summary["failed_count"] and time.time() < deadline:  # Windows: a killed lock lingers
        time.sleep(0.2)
        summary = sync_here(root, "native", "b", 9)
    assert summary["success_sources"] == ["b"]
    assert sync_here(root, a_kind, a_name, 9)["success_sources"] == [a_name]
    assert _ids(root, "raw_b") == list(range(1, 10))
    assert _ids(root, f"raw_{a_name}") == list(range(1, 10))


# --- the lock itself -----------------------------------------------------------------------------


def test_the_refusal_names_the_holder_and_the_pipeline(root: Path) -> None:
    # the registry method: source 'shared' syncs with pipeline name 'shared'; case is ignored
    with syncing_elsewhere(root, "shared") as holder:
        summary, loaded = _run(root, _native("b", "SHARED"), _native("c", "other"))
    assert loaded == ["c"]
    text = _refusal(summary)
    assert text.startswith("Source 'b' was not synced: a sync of source 'shared', which uses")
    assert f"the same dlt pipeline 'SHARED', is running (process {holder.pid}, started " in text
    assert "Nothing was loaded or changed" in text
    assert "put them in one schedule" in text
    # the file watcher queues a rerun only for this phrase (a second sync of the same source)
    assert ALREADY_RUNNING_PHRASE not in text


def test_a_second_sync_of_the_same_source_keeps_its_own_text(root: Path) -> None:
    """The source lock refuses first; the pipeline lock is not even tried."""
    with syncing_elsewhere(root, "shared"):
        summary, _ = _run(root, DataSource(name="shared", type=SourceType.CHESS))
    assert f"'shared' was not synced: {ALREADY_RUNNING_PHRASE}" in _refusal(summary)


def test_the_lock_file_is_named_by_the_case_folded_pipeline_and_never_removed(root: Path) -> None:
    lock = root.joinpath(*LOCKS, "pipeline_shared.lock")
    _run(root, _native("b", "SHARED"))
    # listed by name: on macOS and Windows a stat of either spelling finds the same file
    assert "pipeline_shared.lock" in os.listdir(lock.parent)
    first = lock.stat()
    with pipeline_sync_lock(root, "x", "Shared") as held:
        assert held is None
        with pipeline_sync_lock(root, "y", "shared") as refusal:
            assert refusal is not None and "source 'x'" in refusal
    _run(root, _native("b", "SHARED"))
    assert lock.stat().st_ino == first.st_ino


def test_sources_on_other_pipelines_and_file_sources_are_not_held_back(root: Path) -> None:
    with syncing_elsewhere(root, "shared"):
        csv = DataSource(name="files", type=SourceType.CSV)
        summary, loaded = _run(root, _native("b", "elsewhere"), csv)
    assert loaded == ["b", "files"] and summary["failed_count"] == 0
    assert not root.joinpath(*LOCKS, "pipeline_files.lock").exists()


def test_a_refused_source_waits_for_nothing(root: Path) -> None:
    """Neither lock waits: the refusal comes at once, so no order of the two can deadlock."""
    with pipeline_sync_lock(root, "x", "shared"):
        result: list[Any] = []
        worker = threading.Thread(
            target=lambda: result.append(_run(root, _native("b", "shared"))), daemon=True
        )
        worker.start()
        worker.join(30)
        assert not worker.is_alive()
    assert result[0][1] == []


# A sync in its own process, ended by `os._exit` at one step of taking or letting go of the locks
_KILLED = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from unittest.mock import MagicMock, patch

    from dango.config.models import DataSource, SourceType
    from dango.ingestion import dlt_runner, source_lock
    from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync

    root, step = Path(sys.argv[1]), sys.argv[2]
    real_write, real_unlock = source_lock._write_holder, source_lock._unlock

    def write_holder(path, operation, dir_fd=None, source=None):
        if path.name.startswith("pipeline_") and step == "before_note":
            os._exit(9)
        if path.name.startswith("pipeline_") and step == "half_note":
            path.write_text('{"pid": 12', encoding="utf-8")
            os._exit(9)
        real_write(path, operation, dir_fd, source)

    def pipeline_lock(*args, **kwargs):
        os._exit(9)

    def run_source(self, config, *args, **kwargs):
        if step == "loading":
            os._exit(9)
        return {"status": "success", "source": config.name, "rows_loaded": 0}

    def unlock(fd):
        real_unlock(fd)
        if step == "after_release":
            os._exit(9)

    patches = [
        patch.object(source_lock, "_write_holder", write_holder),
        patch.object(source_lock, "_unlock", unlock),
        patch.object(DltPipelineRunner, "run_source", run_source),
        patch("dango.transformation.generator.DbtModelGenerator", MagicMock()),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ]
    if step == "before_pipeline_lock":
        patches.append(patch.object(dlt_runner, "pipeline_sync_lock", pipeline_lock))
    for p in patches:
        p.start()
    run_sync(root, [DataSource(name="shared", type=SourceType.CHESS)], skip_dbt=True)
    sys.exit(0)
    """
)


@pytest.mark.parametrize(
    "step", ["before_pipeline_lock", "before_note", "half_note", "loading", "after_release"]
)
def test_a_holder_killed_at_any_step_does_not_block_the_next_sync(root: Path, step: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONIOENCODING": "utf-8"}
    done = subprocess.run(
        [sys.executable, "-c", _KILLED, str(root), step],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert done.returncode == 9, done.stdout + done.stderr
    assert _eventually_loads(root, _native("b", "shared")) == ["b"]
    assert _eventually_loads(root, DataSource(name="shared", type=SourceType.CHESS)) == ["shared"]


def _hostile_notes() -> list[tuple[str, Callable[[Path], None]]]:
    def text(value: bytes) -> Callable[[Path], None]:
        return lambda path: path.write_bytes(value)

    def directory(path: Path) -> None:
        path.unlink()
        path.mkdir()

    cases: list[tuple[str, Callable[[Path], None]]] = [
        ("garbage", text(b"\xff\x00 not json")),
        ("list", text(b"[1, 2]")),
        ("wrong types", text(b'{"pid": "1; rm", "started_at": 5, "source": ["x"]}')),
        ("deep", text(b"[" * 3000 + b"]" * 3000)),
        ("huge", text(b'{"pid": 1, "started_at": "x", "pad": "' + b"a" * 5_000_000 + b'"}')),
        ("directory", directory),
    ]
    if sys.platform != "win32":

        def link(path: Path) -> None:
            path.unlink()
            path.symlink_to("/dev/zero")

        def fifo(path: Path) -> None:
            path.unlink()
            os.mkfifo(path)

        cases += [("link to an endless file", link), ("fifo", fifo)]
    return cases


def test_a_hand_made_holder_note_never_hangs_or_breaks_the_refusal(root: Path) -> None:
    note = root.joinpath(*LOCKS, "pipeline_shared.holder.json")
    with syncing_elsewhere(root, "shared"):
        for label, spoil in _hostile_notes():
            if note.is_dir():
                note.rmdir()
            elif note.exists() or note.is_symlink():
                note.unlink()
            note.write_text("{}", encoding="utf-8")
            spoil(note)
            result: list[Any] = []
            worker = threading.Thread(
                target=lambda found=result: found.append(_run(root, _native("b", "shared"))),
                daemon=True,
            )
            worker.start()
            worker.join(30)
            assert not worker.is_alive(), f"the refusal hung on a {label} holder note"
            text = _refusal(result[0][0])
            assert (
                "a sync of another source, which uses the same dlt pipeline 'shared', is "
                "running. Nothing was loaded or changed" in text
            ), label
