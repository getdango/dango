"""tests/unit/test_dbt_lock_holder.py

The dbt lock timeout names what really holds the lock, and a dbt run left behind by a stopped
Dango process counts as holding it until that dbt process ends.
"""

from __future__ import annotations

import gc
import importlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

from dango.exceptions import DbtLockError
from tests.factories.dbt_scaffold import write_dbt_scaffold

importlib.import_module("dango.utils.dbt_lock")
DbtLock = sys.modules["dango.utils.dbt_lock"].DbtLock


def _timeout_message(tmp_path: Path, source: str, operation: str) -> str:
    holder = DbtLock(tmp_path, source=source, operation=operation)
    holder.acquire(timeout=0)
    try:
        with pytest.raises(DbtLockError) as caught:
            DbtLock(tmp_path, source="contender", operation="load:x").acquire(timeout=0)
    finally:
        holder.release()
    return str(caught.value)


@pytest.mark.unit
class TestTimeoutNamesTheHolder:
    def test_a_dbt_run_is_not_called_a_sync(self, tmp_path: Path) -> None:
        message = _timeout_message(tmp_path, "scheduler", "coalesced dbt run")
        assert message.startswith("Sync queue timeout")
        assert "Another sync is still running" not in message
        assert "coalesced dbt run" in message

    def test_the_holders_process_is_named(self, tmp_path: Path) -> None:
        message = _timeout_message(tmp_path, "ui", "dbt run stg_users")
        assert f"process {psutil.Process().pid}" in message

    def test_a_sync_load_is_still_called_a_sync(self, tmp_path: Path) -> None:
        message = _timeout_message(tmp_path, "sync", "load:orders")
        assert message.startswith("Sync queue timeout")
        assert "sync" in message.lower()
        assert "orders" in message


def _leave_orphan_record(project_root: Path, child_pid: int, create_time: float) -> None:
    state = project_root / ".dango" / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "dbt.lock").write_text("", encoding="utf-8")
    dead_holder = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_holder.wait()
    (state / "dbt.lock.json").write_text(
        json.dumps(
            {
                "pid": dead_holder.pid,
                "source": "cli",
                "operation": "dbt run",
                "started_at": "2026-12-01T10:00:00+00:00",
                "hostname": socket.gethostname(),
                "dbt_child": {"pid": child_pid, "create_time": create_time},
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def running_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield child
    finally:
        child.kill()
        child.wait()


@pytest.mark.unit
class TestOrphanedDbt:
    def test_a_live_dbt_left_by_a_dead_holder_blocks_the_lock(
        self, tmp_path: Path, running_child
    ) -> None:
        created = psutil.Process(running_child.pid).create_time()
        _leave_orphan_record(tmp_path, running_child.pid, created)

        with pytest.raises(DbtLockError) as caught:
            DbtLock(tmp_path, source="cli", operation="dbt run").acquire(timeout=0)

        assert str(running_child.pid) in str(caught.value)

    def test_the_lock_is_free_once_that_dbt_has_ended(self, tmp_path: Path, running_child) -> None:
        created = psutil.Process(running_child.pid).create_time()
        _leave_orphan_record(tmp_path, running_child.pid, created)
        running_child.kill()
        running_child.wait()

        lock = DbtLock(tmp_path, source="cli", operation="dbt run")
        assert lock.acquire(timeout=0)
        lock.release()

    def test_a_dbt_that_windows_reports_ended_frees_the_lock(
        self, tmp_path: Path, running_child, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """psutil on Windows can still list a dbt that has ended (same PID, same start time,
        never a zombie); Windows' own answer that it has ended frees the lock."""
        from dango.utils import process

        created = psutil.Process(running_child.pid).create_time()
        _leave_orphan_record(tmp_path, running_child.pid, created)
        monkeypatch.setattr(process, "_ended_but_listed", lambda pid: pid == running_child.pid)

        lock = DbtLock(tmp_path, source="cli", operation="dbt run")
        assert lock.acquire(timeout=0)
        lock.release()

    def test_a_reused_process_id_is_not_taken_for_the_dbt(
        self, tmp_path: Path, running_child
    ) -> None:
        created = psutil.Process(running_child.pid).create_time() - 3600
        _leave_orphan_record(tmp_path, running_child.pid, created)

        lock = DbtLock(tmp_path, source="cli", operation="dbt run")
        assert lock.acquire(timeout=0)
        lock.release()

    def test_the_dbt_run_is_written_to_the_lock_info_and_not_another_child(
        self, tmp_path: Path
    ) -> None:
        """A sync child started at the same moment (another thread) is not mistaken for dbt."""
        from dango.transformation import run_dbt_models

        write_dbt_scaffold(tmp_path)
        children: list[subprocess.Popen] = []
        seen: list[dict | None] = []
        sleeper = "import time; time.sleep(60)"

        def fake_dbt_run(cmd, *_args, **_kwargs) -> subprocess.CompletedProcess:
            # the other child first, then dbt (a console script: interpreter, script, arguments)
            children.append(subprocess.Popen([sys.executable, "-c", sleeper, "sync"]))
            children.append(subprocess.Popen([cmd[0], "-c", sleeper, *cmd[1:]]))
            info_path = tmp_path / ".dango" / "state" / "dbt.lock.json"
            deadline = time.monotonic() + 5
            recorded = None
            while time.monotonic() < deadline and recorded is None:
                time.sleep(0.05)
                recorded = json.loads(info_path.read_text(encoding="utf-8")).get("dbt_child")
            seen.append(recorded)
            return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        lock = DbtLock(tmp_path, source="cli", operation="dbt run")
        lock.acquire(timeout=0)
        try:
            with (
                patch("dango.transformation.subprocess.run", fake_dbt_run),
                patch("dango.transformation._get_dbt_executable", return_value=sys.executable),
            ):
                run_dbt_models(tmp_path)
            after = json.loads((tmp_path / ".dango/state/dbt.lock.json").read_text("utf-8"))
        finally:
            lock.release()
            for child in children:
                child.kill()
                child.wait()

        assert seen and seen[0] is not None
        assert seen[0]["pid"] == children[1].pid  # the dbt run, not the sync child
        assert "dbt_child" not in after  # removed when the run ended

    def test_a_recorded_process_that_is_this_process_is_ignored(self, tmp_path: Path) -> None:
        _leave_orphan_record(tmp_path, os.getpid(), psutil.Process().create_time())

        lock = DbtLock(tmp_path, source="cli", operation="dbt run")
        assert lock.acquire(timeout=0)
        lock.release()


@pytest.mark.unit
def test_a_lock_that_could_not_be_made_is_released_quietly(tmp_path: Path) -> None:
    # Its state folder cannot be made (a file is in the way): the error is raised, and releasing
    # the half-made object when it is collected raises nothing of its own
    (tmp_path / ".dango").write_text("not a folder", encoding="utf-8")
    seen: list[BaseException | None] = []
    old_hook = sys.unraisablehook
    sys.unraisablehook = lambda report: seen.append(report.exc_value)
    try:
        with pytest.raises(OSError):
            DbtLock(tmp_path, source="sync", operation="load")
        gc.collect()
    finally:
        sys.unraisablehook = old_hook
    assert seen == []
