"""tests/unit/test_scheduled_sync_bookkeeping.py

After a stop signal or a dead sync process, the execution rows and status files are closed, and
the dbt models of a source whose data was loaded are marked stale before dbt is started.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dango.platform import sync_process
from dango.platform.scheduling import jobs
from dango.platform.scheduling.history import (
    STATUS_RUNNING,
    get_execution_record,
    get_scheduler_db_path,
    record_start,
)

pytestmark = pytest.mark.unit


def _scheduler_db(root: Path) -> Path:
    migration = (
        Path(__file__).resolve().parents[2]
        / "dango"
        / "migrations"
        / "scheduler"
        / "001_execution_history.py"
    )
    spec = importlib.util.spec_from_file_location("scheduler_migration_001", migration)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db_path = get_scheduler_db_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    module.upgrade(conn)
    conn.commit()
    conn.close()
    return db_path


def _dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def _status_file(root: Path, sync_id: str, **fields: object) -> Path:
    path = root / ".dango" / "state" / f"sync_status_{sync_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")
    return path


class TestStopSignalInTheScheduledJob:
    def test_it_closes_the_row_and_removes_the_status_file(self, tmp_path: Path) -> None:
        status = _status_file(tmp_path, "t1", phase="completed", pid=_dead_pid())
        finished: list[str] = []

        def finish(_root, _name, _record_id, action, **_kw) -> None:
            finished.append(action)

        with (
            patch.object(jobs, "_resolve_sources", return_value=[SimpleNamespace(name="orders")]),
            patch.object(jobs, "_try_record_start", return_value=5),
            patch.object(jobs, "_try_finish_record", side_effect=finish),
            patch.object(jobs, "_broadcast"),
            patch.object(jobs, "_notify"),
            patch.object(jobs, "_add_pending_dbt_source", side_effect=KeyboardInterrupt),
            patch.object(sync_process, "launch_sync_subprocess") as launch,
            patch.object(
                sync_process,
                "poll_sync_status_blocking",
                return_value=(True, {"phase": "completed", "rows_loaded": 3}),
            ),
        ):
            launch.return_value = (MagicMock(), "t1", tmp_path / "log")
            with pytest.raises(KeyboardInterrupt):
                jobs._run_scheduled_sync_impl("nightly", ["orders"], project_root=str(tmp_path))

        assert finished and finished[-1] != "record_completion"
        assert not status.exists()


class TestDeadSyncProcess:
    def test_its_own_row_is_closed(self, tmp_path: Path) -> None:
        db_path = _scheduler_db(tmp_path)
        record_id = record_start(db_path, "scheduler", sources=["orders"])
        _status_file(tmp_path, "t2", phase="data_load", pid=_dead_pid(), record_id=record_id)
        process = MagicMock()
        process.poll.return_value = -9

        with patch("time.sleep"):
            success, _ = sync_process.poll_sync_status_blocking(
                tmp_path, process, source_name="orders", sync_id="t2", sources=["orders"]
            )

        assert success is False
        row = get_execution_record(db_path, record_id)
        assert row is not None and row["status"] != STATUS_RUNNING


class TestRowAlreadyClosedByTheSyncProcess:
    def test_a_row_the_child_closed_is_not_overwritten(self, tmp_path: Path) -> None:
        from dango.platform.scheduling.history import STATUS_FAILED, record_failure
        from dango.platform.scheduling.history_close import record_failure_if_running

        db_path = _scheduler_db(tmp_path)
        record_id = record_start(db_path, "scheduler", sources=["orders"])
        record_failure(db_path, record_id, "its own reason")

        changed = record_failure_if_running(db_path, record_id, "process ended")

        row = get_execution_record(db_path, record_id)
        assert changed is False
        assert row is not None and row["status"] == STATUS_FAILED
        assert row["error"] == "its own reason"

    def test_a_running_row_is_closed(self, tmp_path: Path) -> None:
        from dango.platform.scheduling.history_close import record_failure_if_running

        db_path = _scheduler_db(tmp_path)
        record_id = record_start(db_path, "scheduler", sources=["orders"])

        assert record_failure_if_running(db_path, record_id, "process ended") is True
        row = get_execution_record(db_path, record_id)
        assert row is not None and row["status"] != STATUS_RUNNING


class TestLeftoverStatusFiles:
    def test_only_the_files_of_dead_syncs_are_removed(self, tmp_path: Path) -> None:
        import os

        dead = _status_file(tmp_path, "old1", phase="data_load", pid=_dead_pid())
        alive = _status_file(tmp_path, "live1", phase="data_load", pid=os.getpid())
        no_pid = _status_file(tmp_path, "nopid", phase="starting")

        sync_process.clean_dead_status_files(tmp_path)

        assert not dead.exists()
        assert alive.exists() and no_pid.exists()

    def test_the_watcher_start_removes_a_dead_syncs_status_file(self, tmp_path: Path) -> None:
        dead = _status_file(tmp_path, "old1", phase="data_load", pid=_dead_pid())
        import os

        alive = _status_file(tmp_path, "live1", phase="data_load", pid=os.getpid())

        async def start_and_stop() -> None:
            task = await sync_process.start_sync_status_watcher(tmp_path, poll_interval=0.05)
            await asyncio.sleep(0.1)
            task.cancel()

        with patch("dango.web.routes.websocket.ws_manager.broadcast"):
            asyncio.run(start_and_stop())

        assert not dead.exists()
        assert alive.exists()


class TestModelsAreMarkedStaleBeforeDbt:
    def test_the_pending_sources_are_marked_before_dbt_starts(self, tmp_path: Path) -> None:
        jobs._add_pending_dbt_source(tmp_path, "shop")
        order: list[str] = []

        def marked(_root, sources) -> None:
            order.append(f"stale:{','.join(sources)}")

        def dbt(*_a, **_k) -> tuple[bool, str]:
            order.append("dbt")
            return (True, "ok")

        with (
            patch.object(jobs, "_get_coalesce_seconds", return_value=0),
            patch("dango.utils.dbt_status.mark_source_models_stale", side_effect=marked),
            patch("dango.transformation.run_dbt_models", side_effect=dbt),
            patch("dango.transformation.docs_locked.generate_dbt_docs_locked"),
            patch(
                "dango.platform.common.metabase_lifecycle.stop_metabase_for_writes",
                return_value=False,
            ),
            patch(
                "dango.visualization.metabase.refresh_metabase_connection",
                return_value=(False, None, None),
            ),
        ):
            jobs._run_coalesced_dbt(tmp_path)

        assert order == ["stale:shop", "dbt"]
