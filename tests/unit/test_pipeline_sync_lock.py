"""tests/unit/test_pipeline_sync_lock.py

V4-2: sources that share a dlt pipeline name share one pipeline folder (saved positions, waiting
packages). Two of them synced at the same time let the extract that finished last save the other's
stale cursor, so its next sync stored rows twice. One sync of a pipeline runs at a time now: a sync
of another source on it waits for the running one (up to the run's ``max_lock_wait``), then runs; it
is refused (``already_running``, nothing changed) only when the wait runs out. A killed holder never
blocks the next sync.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import pytest

import dango
from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion import source_lock
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from dango.ingestion.source_lock import (
    ALREADY_RUNNING_PHRASE,
    pipeline_lock_name,
    pipeline_sync_lock,
    source_sync_lock,
)
from dango.utils.sync_history import load_sync_history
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


def _run(root: Path, *configs: DataSource, wait: int = 0) -> tuple[dict[str, Any], list[str]]:
    """`run_sync` of *configs* here with the load replaced and *wait* as `max_lock_wait`."""
    loaded: list[str] = []

    def run_source(self: DltPipelineRunner, config: DataSource, *a: Any, **k: Any) -> Any:
        loaded.append(config.name)
        return {"status": "success", "source": config.name, "rows_loaded": 0}

    with (
        patch.object(DltPipelineRunner, "run_source", autospec=True, side_effect=run_source),
        patch("dango.transformation.generator.DbtModelGenerator", MagicMock()),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        summary = run_sync(root, list(configs), skip_dbt=True, max_lock_wait=wait)
    return summary, loaded


def _in_thread(call: Callable[[], Any], limit: float = 60) -> Any:
    """*call*'s result; fails (never hangs) when it has not returned within *limit* seconds."""
    found: list[Any] = []
    worker = threading.Thread(target=lambda: found.append(call()), daemon=True)
    worker.start()
    worker.join(limit)
    assert not worker.is_alive(), "it did not return"
    return found[0]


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


def _child(root: Path, kind: str, name: str, count: int, gate: Path | None = None) -> Any:
    """A real `run_sync` of *name* in its own process; its output goes to ``<root>/../<name>.log``."""
    log = root.parent / f"{name}_{count}.log"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1"}
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.factories.shared_pipeline_child"]
        + [str(root), kind, name, str(count)]
        + ([str(gate)] if gate else []),
        cwd=REPO_ROOT,
        env=env,
        stdout=log.open("w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
    )
    process.log = log  # type: ignore[attr-defined]
    return process


def _finished(process: Any) -> str:
    process.wait(240)
    out = process.log.read_text(encoding="utf-8")
    assert process.returncode == 0, out
    return out


def _wait_until_waiting(process: Any) -> None:
    """Until *process* says it waits for the pipeline lock (it must not end first)."""
    deadline = time.time() + 180
    while "Waiting for the sync of source" not in process.log.read_text(encoding="utf-8"):
        assert process.poll() is None, process.log.read_text(encoding="utf-8")
        assert time.time() < deadline, "the second sync never waited"
        time.sleep(0.1)


@pytest.mark.parametrize(
    ("pair", "layout", "end"),
    [
        ("native", "local", "finish"),
        ("mixed", "server", "finish"),
        ("mixed", "local", "kill"),
    ],
)
def test_a_sync_of_another_source_on_the_running_pipeline_waits_and_rows_stay_exact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pair: str, layout: str, end: str
) -> None:
    """The audit's race: before V4-2 `b` ran beside `a` and stored ids 4-6 twice; review round 1
    found it refused instead (H1). Now `b` waits for `a`, then runs. *pair*: two `dlt_native` sources with ``pipeline_name: shared``, or the registry method's
    source named ``shared`` and a `dlt_native` one using that name. *layout*: the project's own
    ``.dlt/pipelines``, or the server's ``DLT_DATA_DIR=<project>/.dlt``. *end*: the first sync
    finishes, or is killed mid-extract (its lock must not block the waiting sync).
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
    first = _child(root, a_kind, a_name, 6, gate)
    second = None
    try:
        wait_for(gate / "paused", first, timeout=180)
        second = _child(root, "native", "b", 6)
        _wait_until_waiting(second)
        out = second.log.read_text(encoding="utf-8")
        assert f"source '{a_name}'" in out and "same dlt pipeline 'shared'" in out
        assert _ids(root, "raw_b") == [1, 2, 3]  # nothing of b ran while it waited
        if end == "finish":
            (gate / "go").write_text("1", encoding="utf-8")
            _finished(first)
        else:
            first.kill()
            first.wait(30)
        _finished(second)
    finally:
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(30)

    assert _ids(root, "raw_b") == list(range(1, 7))
    assert sync_here(root, "native", "b", 9)["success_sources"] == ["b"]
    assert sync_here(root, a_kind, a_name, 9)["success_sources"] == [a_name]
    assert _ids(root, "raw_b") == list(range(1, 10))
    assert _ids(root, f"raw_{a_name}") == list(range(1, 10))


def test_two_sources_on_one_pipeline_started_together_both_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H1: two schedules firing at once. Both syncs succeed (one waits), every row once."""
    for key, value in QUIET_ENV.items():
        monkeypatch.setenv(key, value)
    root = tmp_path / "proj"
    write_project(root, ("native", "a"), ("native", "b"))
    for count in (3, 6):
        started = [_child(root, "native", name, count) for name in ("a", "b")]
        try:
            for process in started:
                _finished(process)
        finally:
            for process in started:
                if process.poll() is None:
                    process.kill()
                    process.wait(30)
    assert _ids(root, "raw_a") == list(range(1, 7))
    assert _ids(root, "raw_b") == list(range(1, 7))


# --- the lock itself -----------------------------------------------------------------------------


def test_a_sync_waits_for_the_pipeline_then_runs(root: Path) -> None:
    held = threading.Event()

    def hold() -> None:
        with pipeline_sync_lock(root, "a", "shared"):
            held.set()
            time.sleep(1.5)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    held.wait(30)
    began = time.monotonic()
    summary, loaded = _in_thread(lambda: _run(root, _native("b", "shared"), wait=60))
    assert loaded == ["b"] and summary["failed_count"] == 0
    assert time.monotonic() - began >= 1.0


def test_a_wait_that_runs_out_refuses_and_names_the_wait(root: Path) -> None:
    with syncing_elsewhere(root, "shared") as holder:
        began = time.monotonic()
        summary, loaded = _in_thread(
            lambda: _run(root, _native("b", "SHARED"), _native("c", "other"), wait=2)
        )
        took = time.monotonic() - began
    assert loaded == ["c"] and 2 <= took < 30
    text = _refusal(summary)
    assert text.startswith("Source 'b' was not synced: a sync of source 'shared', which uses")
    assert (
        f"the same dlt pipeline 'SHARED', was still running (process {holder.pid}, started " in text
    )
    assert "after waiting 2 seconds. Nothing was loaded or changed" in text
    assert "put them in one schedule" in text
    # the file watcher queues a rerun only for this phrase (a second sync of the same source)
    assert ALREADY_RUNNING_PHRASE not in text


def test_with_no_wait_the_refusal_says_it_is_running(root: Path) -> None:
    with syncing_elsewhere(root, "shared") as holder:
        summary, _ = _run(root, _native("b", "shared"))
    text = _refusal(summary)
    assert f"pipeline 'shared', is running (process {holder.pid}, started " in text


def test_ctrl_c_while_waiting_stops_the_sync_and_releases_everything(root: Path) -> None:
    real_try = source_lock._try_lock
    tries: list[int] = []

    def try_lock(fd: int) -> bool:
        # b's source lock, then the pipeline lock (busy); Ctrl+C arrives during the wait
        tries.append(fd)
        if len(tries) > 2:
            raise KeyboardInterrupt
        return real_try(fd)

    with pipeline_sync_lock(root, "a", "shared"):
        with patch.object(source_lock, "_try_lock", try_lock):
            summary, loaded = _run(root, _native("b", "shared"), _native("c", "other"), wait=60)
    assert loaded == [] and summary["interrupted"] is True
    assert summary["interrupted_source"] == "b"
    history = load_sync_history(root, "b", limit=1)[0]
    assert "interrupted while waiting" in history["error_message"]
    assert "Nothing was loaded or changed" in history["error_message"]
    # b's own lock and the pipeline lock are free again
    assert _run(root, _native("b", "shared"))[1] == ["b"]


def test_a_second_sync_of_the_same_source_keeps_its_own_text_and_takes_no_pipeline_lock(
    root: Path,
) -> None:
    """The source lock refuses first (no wait); the pipeline lock is not even opened."""
    opened: list[str] = []
    real_open = source_lock._open_lock_file

    def spy(path: Path, dir_fd: int | None = None) -> int:
        opened.append(path.name)
        return real_open(path, dir_fd)

    with source_sync_lock(root, "b"):
        with patch.object(source_lock, "_open_lock_file", spy):
            summary, _ = _in_thread(lambda: _run(root, _native("b", "shared"), wait=60))
    assert f"'b' was not synced: {ALREADY_RUNNING_PHRASE}" in _refusal(summary)
    assert opened == ["source_b.lock"]


def test_the_lock_file_is_named_by_a_digest_of_the_case_folded_name_and_never_removed(
    root: Path,
) -> None:
    name = pipeline_lock_name("shared")
    _run(root, _native("b", "SHARED"))
    folder = root.joinpath(*LOCKS)
    # listed by name: on macOS and Windows a stat of another spelling would find the same file
    found = sorted(n for n in os.listdir(folder) if n.startswith("pipeline_"))
    assert found == sorted([name, name.replace(".lock", ".holder.json")])
    first = (folder / name).stat()
    _run(root, _native("b", "SHARED"))
    assert (folder / name).stat().st_ino == first.st_ino


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("Shared", "sHARED"),
        ("x" * 300, "X" * 300),
        (unicodedata.normalize("NFC", "café"), unicodedata.normalize("NFD", "CAFÉ")),
        ("con", "CON"),
        ("a b:c*?<>|\\", "A B:C*?<>|\\"),
        ("..", ".."),
    ],
    ids=["case", "300 characters", "nfc-nfd", "reserved on windows", "odd characters", "dots"],
)
def test_every_spelling_of_one_pipeline_folder_is_one_lock(
    root: Path, one: str, other: str
) -> None:
    lock = pipeline_lock_name(one)
    assert lock == pipeline_lock_name(other) and len(lock.encode("utf-8")) <= 80
    assert lock.startswith("pipeline_") and lock.endswith(".lock")
    assert all(c.isascii() and (c.isalnum() or c in "_-.") for c in lock)
    with pipeline_sync_lock(root, "x", one) as held:
        assert held is None
        with pipeline_sync_lock(root, "y", other) as refusal:
            assert refusal is not None and "source 'x'" in refusal
    assert pipeline_lock_name("shared") != pipeline_lock_name("shared2")


def test_sources_on_other_pipelines_and_file_sources_are_not_held_back(root: Path) -> None:
    with syncing_elsewhere(root, "shared"):
        csv = DataSource(name="files", type=SourceType.CSV)
        summary, loaded = _run(root, _native("b", "elsewhere"), csv, wait=60)
    assert loaded == ["b", "files"] and summary["failed_count"] == 0
    assert not any("files" in n for n in os.listdir(root.joinpath(*LOCKS)) if "pipeline" in n)


# A sync in its own process, ended by `os._exit` at one step of taking or letting go of the locks
_KILLED = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from tests.factories.failure_injection import hard_kill
    from unittest.mock import MagicMock, patch

    from dango.config.models import DataSource, SourceType
    from dango.ingestion import dlt_runner, source_lock
    from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync

    root, step = Path(sys.argv[1]), sys.argv[2]
    real_write, real_unlock = source_lock._write_holder, source_lock._unlock

    def write_holder(path, operation, dir_fd=None, source=None):
        if path.name.startswith("pipeline_") and step == "before_note":
            hard_kill(9)
        if path.name.startswith("pipeline_") and step == "half_note":
            path.write_text('{"pid": 12', encoding="utf-8")
            hard_kill(9)
        real_write(path, operation, dir_fd, source)

    def pipeline_lock(*args, **kwargs):
        hard_kill(9)

    def run_source(self, config, *args, **kwargs):
        if step == "loading":
            hard_kill(9)
        return {"status": "success", "source": config.name, "rows_loaded": 0}

    def unlock(fd):
        real_unlock(fd)
        if step == "after_release":
            hard_kill(9)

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

        def link_to_a_note(path: Path) -> None:
            # a link is never followed, even to a well-formed note
            target = path.parent / "elsewhere.json"
            target.write_text(
                '{"pid": 4242, "started_at": "then", "source": "linked"}', encoding="utf-8"
            )
            path.unlink()
            path.symlink_to(target)

        cases += [
            ("link to an endless file", link),
            ("fifo", fifo),
            ("link to a note", link_to_a_note),
        ]
    return cases


def test_a_hand_made_holder_note_never_hangs_or_breaks_the_refusal(root: Path) -> None:
    note = root.joinpath(*LOCKS, pipeline_lock_name("shared").replace(".lock", ".holder.json"))
    with syncing_elsewhere(root, "shared"):
        for label, spoil in _hostile_notes():
            if note.is_dir():
                note.rmdir()
            elif note.exists() or note.is_symlink():
                note.unlink()
            note.write_text("{}", encoding="utf-8")
            spoil(note)
            summary, _ = _in_thread(lambda: _run(root, _native("b", "shared"), wait=1), 30)
            text = _refusal(summary)
            assert (
                "a sync of another source, which uses the same dlt pipeline 'shared', was still "
                "running after waiting 1 second. Nothing was loaded or changed" in text
            ), label
