"""tests/unit/test_schedule_timeout_reload.py

A changed `timeout_minutes` of a schedule reaches the stored job on reload, keeping its next run.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from apscheduler.triggers.cron import CronTrigger

from dango.config.schedules import ScheduleConfig, reload_schedules

pytestmark = pytest.mark.unit

NEXT_RUN = datetime.fromisoformat("2026-12-07T06:00:00")


def _scheduler_with(kwargs: dict) -> MagicMock:
    job = MagicMock()
    job.id = "schedule:my_sync"
    job.trigger = CronTrigger.from_crontab("0 6 * * *")
    job.kwargs = kwargs
    job.next_run_time = NEXT_RUN
    scheduler = MagicMock()
    scheduler.get_jobs.return_value = [job]
    return scheduler


def _stored(timeout: int | None, *, with_key: bool = True) -> dict:
    kwargs = {
        "schedule_name": "my_sync",
        "sources": ["csv"],
        "project_root": str(Path("/tmp/project")),
        "skip_dbt": False,
    }
    if with_key:
        kwargs["_timeout_minutes"] = timeout
    return kwargs


def _schedule(timeout: int | None) -> list[ScheduleConfig]:
    return [
        ScheduleConfig(name="my_sync", cron="0 6 * * *", sources=["csv"], timeout_minutes=timeout)
    ]


def test_a_changed_timeout_replaces_the_stored_job_and_keeps_its_next_run() -> None:
    scheduler = _scheduler_with(_stored(60))

    result = reload_schedules(scheduler, _schedule(5), Path("/tmp/project"))

    assert result.updated == ["my_sync"]
    scheduler.remove_job.assert_called_once_with("schedule:my_sync")
    _, added = scheduler.add_job.call_args
    assert added["kwargs"]["_timeout_minutes"] == 5
    assert added["next_run_time"] == NEXT_RUN


def test_the_same_timeout_leaves_the_job_alone() -> None:
    scheduler = _scheduler_with(_stored(5))

    result = reload_schedules(scheduler, _schedule(5), Path("/tmp/project"))

    assert result.unchanged == ["my_sync"]
    scheduler.remove_job.assert_not_called()
    scheduler.add_job.assert_not_called()


def test_removing_the_timeout_is_a_change() -> None:
    scheduler = _scheduler_with(_stored(30))

    result = reload_schedules(scheduler, _schedule(None), Path("/tmp/project"))

    assert result.updated == ["my_sync"]
    assert scheduler.add_job.call_args.kwargs["kwargs"]["_timeout_minutes"] is None


def test_a_job_stored_without_a_timeout_gets_one_once() -> None:
    scheduler = _scheduler_with(_stored(None, with_key=False))

    result = reload_schedules(scheduler, _schedule(5), Path("/tmp/project"))

    assert result.updated == ["my_sync"]
    assert scheduler.add_job.call_args.kwargs["kwargs"]["_timeout_minutes"] == 5


def test_a_job_stored_without_a_timeout_and_a_schedule_without_one_is_unchanged() -> None:
    scheduler = _scheduler_with(_stored(None, with_key=False))

    result = reload_schedules(scheduler, _schedule(None), Path("/tmp/project"))

    assert result.unchanged == ["my_sync"]
    scheduler.add_job.assert_not_called()
