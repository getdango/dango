"""tests/unit/test_sync_deadline_rules.py

The parts of the sync time limit (WP-127) on their own: a scheduled sync job gets no thread
injection, the record a stopped sync gets, and a poller without a limit never stops the sync.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dango.platform import sync_deadline
from dango.utils.sync_history import load_sync_history, save_sync_history_entry

pytestmark = pytest.mark.unit


def _service(tmp_path: Path) -> Any:
    with (
        patch("dango.platform.scheduling.scheduler.SQLAlchemyJobStore"),
        patch("dango.platform.scheduling.scheduler.AsyncIOScheduler") as scheduler_cls,
    ):
        scheduler_cls.return_value = MagicMock(running=False)
        from dango.platform.scheduling.scheduler import SchedulerService

        return SchedulerService(tmp_path)


class TestNoInjectionForSyncJobs:
    def test_a_job_that_keeps_its_own_limit_runs_in_the_calling_thread(
        self, tmp_path: Path
    ) -> None:
        from dango.platform.scheduling import resilience

        ran_in: list[threading.Thread] = []
        with patch.object(resilience, "_execute_with_timeout") as injected:
            result = resilience.run_with_resilience(
                lambda: ran_in.append(threading.current_thread()) or "done",
                scheduler_service=_service(tmp_path),
                job_id="sync_hourly",
                resilience=resilience.ResilienceConfig(timeout_minutes=1, max_retries=1),
                inject_timeout=False,
            )
        assert result == "done"
        assert ran_in == [threading.current_thread()]
        injected.assert_not_called()

    def test_other_jobs_keep_the_injected_timeout(self, tmp_path: Path) -> None:
        from dango.platform.scheduling import resilience

        with patch.object(resilience, "_execute_with_timeout", return_value="ok") as injected:
            resilience.run_with_resilience(
                lambda: "ok",
                scheduler_service=_service(tmp_path),
                job_id="dbt_hourly",
                resilience=resilience.ResilienceConfig(timeout_minutes=2, max_retries=1),
            )
        assert injected.call_args.args[3] == 120


class TestScheduleLimit:
    @pytest.mark.parametrize(
        ("kwargs", "minutes"),
        [({}, 60), ({"_timeout_minutes": 240}, 240), ({"_timeout_minutes": 5}, 5)],
    )
    def test_the_schedule_sets_the_limit_with_no_cap(
        self, kwargs: dict[str, Any], minutes: int
    ) -> None:
        from dango.platform.scheduling.jobs import _schedule_limit_minutes

        assert _schedule_limit_minutes(kwargs) == minutes

    @pytest.mark.parametrize("bad", [0, -3, None, "90", True])
    def test_an_unusable_value_falls_back_to_the_default(self, bad: Any) -> None:
        from dango.platform.scheduling.jobs import _schedule_limit_minutes

        assert _schedule_limit_minutes({"_timeout_minutes": bad}) == 60


class TestRecordStoppedSync:
    def _entry(self, at: datetime, status: str) -> dict[str, Any]:
        return {"timestamp": at.isoformat(), "status": status, "rows_processed": 0}

    def test_a_source_without_an_entry_since_the_start_gets_one(self, tmp_path: Path) -> None:
        started = datetime.now(tz=timezone.utc)
        save_sync_history_entry(tmp_path, "a", self._entry(started - timedelta(hours=1), "success"))

        sync_deadline.record_stopped_sync(tmp_path, ["a", "b"], "stopped at the limit", started)

        for source in ("a", "b"):
            newest = load_sync_history(tmp_path, source, limit=1)[0]
            assert newest["status"] == "failed"
            assert newest["error_message"] == "stopped at the limit"

    def test_the_entry_the_stopped_sync_wrote_is_kept_alone(self, tmp_path: Path) -> None:
        started = datetime.now(tz=timezone.utc)
        save_sync_history_entry(tmp_path, "a", self._entry(started, "interrupted"))

        sync_deadline.record_stopped_sync(tmp_path, ["a"], "stopped at the limit", started)

        assert [e["status"] for e in load_sync_history(tmp_path, "a")] == ["interrupted"]

    @pytest.mark.parametrize("closed_by_the_sync", [False, True])
    def test_the_execution_row_is_closed_with_the_reason(
        self, tmp_path: Path, closed_by_the_sync: bool
    ) -> None:
        # a running row, or one the sync closed itself as "stopped by a signal", gets the limit
        import sqlite3

        from dango.platform.scheduling.history import record_failure, record_start
        from tests.unit.test_schedule_history_api import _create_db

        (tmp_path / ".dango").mkdir()
        db_path = _create_db(tmp_path / ".dango")
        record_id = record_start(db_path, "ui", sources=["a"])
        if closed_by_the_sync:
            record_failure(db_path, record_id, "Sync stopped by a signal")
        sync_deadline.record_stopped_sync(
            tmp_path, ["a"], "stopped at the limit", datetime.now(tz=timezone.utc), record_id
        )
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute("select status, error from execution_history").fetchone()
        finally:
            conn.close()
        assert row == ("failed", "stopped at the limit")

    def test_a_failing_step_does_not_stop_the_others(self, tmp_path: Path) -> None:
        with (
            patch("dango.utils.sync_history.save_sync_history_entry", side_effect=OSError("full")),
            patch("dango.utils.activity_log.log_activity") as logged,
        ):
            sync_deadline.record_stopped_sync(
                tmp_path, ["a"], "stopped", datetime.now(tz=timezone.utc)
            )
        logged.assert_called_once()

    def test_the_web_helper_does_nothing_for_a_sync_that_did_not_time_out(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        with patch.object(sync_deadline, "finish_timed_out") as finish:
            for result in (None, {"error": "boom"}, {"timed_out": False}):
                asyncio.run(
                    sync_deadline.finish_if_timed_out(
                        tmp_path, MagicMock(), "id", ["a"], result, datetime.now(tz=timezone.utc)
                    )
                )
        finish.assert_not_called()


class TestPollerWithoutLimit:
    def test_no_limit_means_the_sync_is_never_stopped(self, tmp_path: Path) -> None:
        """The blocking poller with no max_poll_time waits for the sync, however long it takes."""
        from dango.platform import sync_process

        status_dir = tmp_path / ".dango" / "state"
        status_dir.mkdir(parents=True)
        status = status_dir / "sync_status_s1.json"
        process = MagicMock()
        process.poll.return_value = None
        clock = iter(range(0, 10**9, 3600))
        polls = {"n": 0}

        def sleep(_: float) -> None:
            polls["n"] += 1
            if polls["n"] == 5:  # five "hours" later the sync finishes
                status.write_text(json.dumps({"phase": "completed", "status": "success"}))

        with (
            patch.object(sync_process.time, "sleep", side_effect=sleep),
            patch.object(sync_process.time, "time", side_effect=lambda: float(next(clock))),
            patch.object(sync_process.time, "monotonic", side_effect=lambda: float(next(clock))),
            patch("dango.platform.sync_stop.request_stop") as stop,
        ):
            success, _ = sync_process.poll_sync_status_blocking(
                tmp_path, process, "src", sync_id="s1", poll_interval=0.01
            )
        assert success is True
        stop.assert_not_called()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()
