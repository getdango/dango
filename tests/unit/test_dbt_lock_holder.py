"""tests/unit/test_dbt_lock_holder.py

The dbt lock timeout names what really holds the lock, and a dbt run left behind by a stopped
Dango process counts as holding it until that dbt process ends.
"""

from __future__ import annotations

import importlib
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import psutil
import pytest

from dango.exceptions import DbtLockError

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

    def test_a_reused_process_id_is_not_taken_for_the_dbt(
        self, tmp_path: Path, running_child
    ) -> None:
        created = psutil.Process(running_child.pid).create_time() - 3600
        _leave_orphan_record(tmp_path, running_child.pid, created)

        lock = DbtLock(tmp_path, source="cli", operation="dbt run")
        assert lock.acquire(timeout=0)
        lock.release()

    def test_a_dbt_started_by_this_process_is_written_to_the_lock_info(
        self, tmp_path: Path
    ) -> None:
        from dango.transformation import run_dbt_models

        children: list[subprocess.Popen] = []
        seen: list[dict | None] = []

        def fake_dbt_run(*_args, **_kwargs) -> subprocess.CompletedProcess:
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            children.append(child)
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
            with patch("dango.transformation.subprocess.run", fake_dbt_run):
                run_dbt_models(tmp_path)
        finally:
            lock.release()
            for child in children:
                child.kill()
                child.wait()

        assert seen and seen[0] is not None
        recorded = seen[0]
        assert recorded["pid"] == children[0].pid
