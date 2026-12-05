"""tests/unit/test_sync_source_lock.py

Only one sync of a source runs at a time; a finished or dead holder never blocks the next one.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from dango.ingestion.dlt_runner import run_sync
from dango.utils.sync_history import load_sync_history
from tests.factories.sync_holder import run_here, source, syncing_elsewhere

pytestmark = pytest.mark.unit


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / ".dango").mkdir(parents=True)
    (project / "data").mkdir()
    return project


def _refused(summary: dict[str, Any]) -> str:
    """The error of the one refused source."""
    assert summary["failed_count"] == 1
    failed = summary["failed_sources"][0]
    assert failed["error_type"] == "already_running"
    return str(failed["error"])


def test_a_second_sync_of_a_running_source_loads_nothing_and_says_why(root: Path) -> None:
    with syncing_elsewhere(root, "orders") as holder:
        summary, loaded = run_here(root, "orders", full_refresh=True)
        history = load_sync_history(root, "orders", limit=1)

    assert loaded == []
    error = _refused(summary)
    assert "'orders' was not synced: a sync of this source is already running" in error
    assert f"process {holder.pid}," in error
    assert "Nothing was loaded or changed" in error
    assert summary["success_count"] == 0
    assert history[0]["status"] == "failed" and history[0]["error_message"] == error


def test_the_next_sync_runs_once_the_first_has_finished(root: Path) -> None:
    with syncing_elsewhere(root, "orders"):
        assert run_here(root, "orders")[1] == []
    summary, loaded = run_here(root, "orders")
    assert loaded == ["orders"] and summary["failed_count"] == 0


def test_a_holder_that_was_killed_does_not_block(root: Path) -> None:
    with syncing_elsewhere(root, "orders") as holder:
        assert run_here(root, "orders")[1] == []
        holder.kill()
        # Windows can take a moment to drop the locks of a process that was ended
        deadline = time.time() + 30
        summary, loaded = run_here(root, "orders")
        while not loaded and time.time() < deadline:
            time.sleep(0.2)
            summary, loaded = run_here(root, "orders")
    assert loaded == ["orders"] and summary["failed_count"] == 0


def test_other_sources_of_the_same_run_still_sync(root: Path) -> None:
    with syncing_elsewhere(root, "orders"):
        summary, loaded = run_here(root, "orders", "customers", "invoices")
    assert loaded == ["customers", "invoices"]
    assert summary["success_sources"] == ["customers", "invoices"]
    _refused(summary)


def test_two_threads_of_one_process_cannot_both_load_a_source(root: Path) -> None:
    """The web server and the MCP server run syncs in their own process, not a subprocess."""
    inner: list[dict[str, Any]] = []

    def load(name: str) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def second() -> None:
            inner.append(run_sync(root, [source("orders")], skip_dbt=True))

        other = threading.Thread(target=second)
        other.start()
        other.join(60)

    summary, loaded = run_here(root, "orders", load=load)
    assert loaded == ["orders"] and summary["failed_count"] == 0
    assert f"process {os.getpid()}," in _refused(inner[0])


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
def test_a_sync_that_ends_in_an_error_releases_the_source(root: Path, error: BaseException) -> None:
    def load(name: str) -> None:
        raise error

    with pytest.raises(type(error)):
        run_here(root, "orders", load=load)
    assert run_here(root, "orders")[1] == ["orders"]


def test_lock_files_are_kept_between_syncs(root: Path) -> None:
    """Unlinking a locked file would let a later sync lock a new file beside the held one."""
    lock_file = root / ".dango" / "state" / "sync_locks" / "source_orders.lock"
    run_here(root, "orders")
    first = lock_file.stat()
    run_here(root, "orders")
    assert lock_file.stat().st_ino == first.st_ino


def test_a_lock_file_this_user_cannot_write_still_locks(root: Path) -> None:
    """A lock file left by a sync run as another user (sudo) is still honoured."""
    run_here(root, "orders")
    lock_file = root / ".dango" / "state" / "sync_locks" / "source_orders.lock"
    lock_file.chmod(0o444)
    try:
        with syncing_elsewhere(root, "orders"):
            assert run_here(root, "orders")[1] == []
        assert run_here(root, "orders")[1] == ["orders"]
    finally:
        lock_file.chmod(0o644)


def test_a_lock_that_cannot_be_made_does_not_stop_the_sync(root: Path) -> None:
    (root / ".dango" / "state").mkdir()
    (root / ".dango" / "state" / "sync_locks").write_text("not a directory", encoding="utf-8")
    summary, loaded = run_here(root, "orders")
    assert loaded == ["orders"] and summary["failed_count"] == 0
