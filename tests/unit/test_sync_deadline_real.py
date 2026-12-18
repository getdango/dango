"""tests/unit/test_sync_deadline_real.py

A real dlt + DuckDB scheduled sync, stopped by its schedule's deadline (no injected exception):
the job records a timeout on its one execution row, the sync's history has one entry for the run,
nothing of the sync is left running, and the next sync loads each row once.
"""

from __future__ import annotations

import contextlib
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
import yaml

import dango
from dango.platform import sync_process, sync_stop
from dango.platform.scheduling import jobs
from tests.unit.test_schedule_history_api import _create_db

pytestmark = pytest.mark.unit

ROWS = 60

# An incremental append source that is slow while the file "slow" exists. With "swallow" it also
# ignores SIGTERM from inside the extract, as a source stuck in a long call would.
SOURCE = textwrap.dedent(
    f"""
    import signal
    import time
    from pathlib import Path

    import dlt

    ROOT = Path(__file__).resolve().parents[1]


    @dlt.source
    def slow_source():
        @dlt.resource(write_disposition="append")
        def ticks(cursor=dlt.sources.incremental("id", initial_value=-1)):
            for i in range({ROWS}):
                if i <= cursor.last_value:
                    continue
                if (ROOT / "slow").exists():
                    if i == 10:
                        if (ROOT / "swallow").exists():
                            signal.signal(signal.SIGTERM, signal.SIG_IGN)
                        (ROOT / "extracting").write_text("yes", encoding="utf-8")
                    if i >= 10:
                        time.sleep(1)
                yield {{"id": i}}

        return ticks
    """
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".dango").mkdir(parents=True)
    (home / ".dango" / "config.yml").write_text(
        "telemetry: false\ndlt_telemetry: false\ndbt_telemetry: false\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for name, value in (
        ("DO_NOT_TRACK", "1"),
        ("DANGO_TELEMETRY", "false"),
        ("RUNTIME__DLTHUB_TELEMETRY", "false"),
        ("PYTHONPATH", str(Path(dango.__file__).resolve().parents[1])),
    ):
        monkeypatch.setenv(name, value)
    root = tmp_path / "proj"
    (root / ".dango").mkdir(parents=True)
    (root / "data").mkdir()
    _create_db(root / ".dango")
    (root / "custom_sources").mkdir()
    (root / "custom_sources" / "slow_src.py").write_text(SOURCE, encoding="utf-8")
    (root / ".dango" / "project.yml").write_text(
        yaml.safe_dump(
            {
                "project": {
                    "name": "Deadline",
                    "created": "2026-01-01T00:00:00",
                    "created_by": "test",
                    "purpose": "test",
                }
            }
        ),
        encoding="utf-8",
    )
    (root / ".dango" / "sources.yml").write_text(
        yaml.safe_dump(
            {
                "version": "1.0",
                "sources": [
                    {
                        "name": "slow",
                        "type": "dlt_native",
                        "enabled": True,
                        "dlt_native": {
                            "source_module": "slow_src",
                            "source_function": "slow_source",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return root


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[Any]]]:
    started: list[subprocess.Popen[Any]] = []
    yield started
    for child in started:
        if child.poll() is None:
            child.kill()
            child.wait(10)


class Service:
    """The parts of the scheduler service a scheduled job uses (cancel flags, its execution row)."""

    def __init__(self) -> None:
        self.flags: dict[str, threading.Event] = {}
        self._running_records: dict[str, int] = {}
        self._on_retry_callbacks: list[Any] = []
        self._on_timeout_callbacks: list[Any] = []
        self._on_cancel_callbacks: list[Any] = []

    def _register_cancel_flag(self, job_id: str) -> threading.Event:
        self.flags[job_id] = threading.Event()
        return self.flags[job_id]

    def _clear_cancel_flag(self, job_id: str) -> None:
        self.flags.pop(job_id, None)

    def is_cancelled(self, job_id: str) -> bool:
        flag = self.flags.get(job_id)
        return flag is not None and flag.is_set()

    def register_execution(self, job_id: str, record_id: int) -> None:
        self._running_records[job_id] = record_id


def _run_job(
    root: Path, children: list[subprocess.Popen[Any]], limit_seconds: float | None = None
) -> None:
    """Run the scheduled job for real; *limit_seconds* stands in for a short timeout_minutes."""
    real_launch = sync_process.launch_sync_subprocess
    real_poll = sync_process.poll_sync_status_blocking

    def launch(*args: Any, **kwargs: Any) -> Any:
        launched = real_launch(*args, **kwargs)
        children.append(launched[0])
        return launched

    def poll(*args: Any, **kwargs: Any) -> Any:
        if limit_seconds is not None:
            kwargs["max_poll_time"] = limit_seconds
        kwargs["poll_interval"] = 0.2
        return real_poll(*args, **kwargs)

    previous = jobs._scheduler_service
    jobs._scheduler_service = Service()  # the production path: a service is running
    try:
        with (
            patch("dango.platform.sync_process.launch_sync_subprocess", launch),
            patch("dango.platform.sync_process.poll_sync_status_blocking", poll),
            patch("dango.platform.scheduling.jobs._check_freshness"),
            patch("dango.platform.scheduling.jobs._broadcast"),
        ):
            jobs.run_scheduled_sync("hourly", ["slow"], project_root=str(root), skip_dbt=True)
    finally:
        jobs._scheduler_service = previous


def _rows(root: Path) -> tuple[int, int]:
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        row = conn.execute("select count(*), count(distinct id) from raw_slow.ticks").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0]), int(row[1])


def _execution_rows(root: Path) -> list[tuple[str, str]]:
    conn = sqlite3.connect(root / ".dango" / "scheduler.db")
    try:
        return conn.execute(
            "select schedule_name, status from execution_history order by id"
        ).fetchall()
    finally:
        conn.close()


def _history(root: Path) -> list[dict[str, Any]]:
    from dango.utils.sync_history import load_sync_history

    return load_sync_history(root, "slow", limit=100)


def test_a_scheduled_sync_writes_one_execution_row(
    project: Path, children: list[subprocess.Popen[Any]]
) -> None:
    _run_job(project, children)
    assert children[-1].wait(60) == 0
    assert _execution_rows(project) == [("hourly", "success")]
    assert _rows(project) == (ROWS, ROWS)


@pytest.mark.parametrize("ignores_stop_signal", [False, True], ids=["graceful", "killed"])
def test_a_sync_past_its_deadline_is_stopped_and_the_next_run_loads_each_row_once(
    project: Path,
    children: list[subprocess.Popen[Any]],
    monkeypatch: pytest.MonkeyPatch,
    ignores_stop_signal: bool,
) -> None:
    monkeypatch.setattr(sync_stop, "STOP_GRACE_SECONDS", 3.0)
    (project / "slow").write_text("yes", encoding="utf-8")
    if ignores_stop_signal:
        (project / "swallow").write_text("yes", encoding="utf-8")

    _run_job(project, children, limit_seconds=12)

    child = children[0]
    assert child.poll() is not None, "the sync outlived its deadline"
    assert (project / "extracting").exists(), "the deadline came before the extract started"
    if ignores_stop_signal:
        # Windows has no SIGKILL: terminate() ends the process at once with exit code 1
        assert child.returncode == (1 if sys.platform == "win32" else -signal.SIGKILL)
    assert _execution_rows(project) == [("hourly", "timeout")]
    entries = _history(project)
    assert len(entries) == 1, entries
    assert entries[0]["status"] in ("failed", "interrupted")

    # the next run, not slowed down, loads each row once
    (project / "slow").unlink()
    with contextlib.suppress(FileNotFoundError):
        (project / "swallow").unlink()
    _run_job(project, children)
    assert children[-1].wait(60) == 0
    assert _rows(project) == (ROWS, ROWS)
    assert _execution_rows(project)[-1] == ("hourly", "success")
