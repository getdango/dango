"""tests/unit/test_scheduled_sync_timeout_real.py

A real dlt + DuckDB scheduled sync that times out is stopped, and the next sync loads each row once.
"""

from __future__ import annotations

import contextlib
import importlib
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
import yaml

import dango
from dango.exceptions import JobTimeoutError
from dango.platform import sync_process
from dango.platform.scheduling import jobs
from dango.platform.scheduling.resilience import _raise_in_thread
from tests.unit.test_schedule_history_api import _create_db

pytestmark = pytest.mark.unit

ROWS = 120
STOP_MODULE = "dango.platform.sync_stop"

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
                    time.sleep(0.1)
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
        ("DBT_SEND_ANONYMOUS_USAGE_STATS", "false"),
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
                    "name": "Timeout",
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


def _run_job(
    root: Path, children: list[subprocess.Popen[Any]], *, time_out: bool
) -> list[tuple[str, bool]]:
    """Run the scheduled job; with *time_out*, inject the timeout once rows are being extracted."""
    real_launch = sync_process.launch_sync_subprocess
    records: list[tuple[str, bool]] = []
    thread_id = threading.get_ident()
    done = threading.Event()

    def fire() -> None:
        deadline = time.time() + 60
        while not done.is_set() and time.time() < deadline:
            if (root / "extracting").exists():
                _raise_in_thread(thread_id, JobTimeoutError)
                return
            time.sleep(0.05)

    def launch(*args: Any, **kwargs: Any) -> Any:
        launched = real_launch(*args, **kwargs)
        children.append(launched[0])
        return launched

    def record(_root: Any, _name: Any, _record_id: Any, action: str, **_kwargs: Any) -> None:
        records.append((action, any(child.poll() is None for child in children)))

    watcher = threading.Thread(target=fire, daemon=True)
    previous = jobs._scheduler_service
    jobs._scheduler_service = None
    try:
        with (
            patch("dango.platform.sync_process.launch_sync_subprocess", launch),
            patch("dango.platform.scheduling.jobs._try_finish_record", record),
            patch("dango.platform.scheduling.jobs._check_freshness"),
            # an event loop left by another test would block here, inside "except Exception",
            # and swallow the injected timeout
            patch("dango.platform.scheduling.jobs._broadcast"),
        ):
            if time_out:
                watcher.start()
            jobs.run_scheduled_sync("hourly", ["slow"], project_root=str(root), skip_dbt=True)
    finally:
        done.set()
        jobs._scheduler_service = previous
    return records


def _rows(root: Path) -> tuple[int, int]:
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        row = conn.execute("select count(*), count(distinct id) from raw_slow.ticks").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0]), int(row[1])


def _child_records(root: Path) -> list[tuple[str, str]]:
    """The execution records the sync process wrote for itself."""
    conn = sqlite3.connect(root / ".dango" / "scheduler.db")
    try:
        return conn.execute(
            "select status, coalesce(error, '') from execution_history order by id"
        ).fetchall()
    finally:
        conn.close()


def _run_again(root: Path, children: list[subprocess.Popen[Any]]) -> None:
    (root / "slow").unlink()
    (root / "extracting").unlink()
    records = _run_job(root, children, time_out=False)
    assert [action for action, _running in records] == ["record_completion"]
    # a completed sync is left to exit by itself, which may be after the job is recorded
    assert children[-1].wait(30) == 0
    assert _rows(root) == (ROWS, ROWS)


def test_timed_out_sync_stops_cleanly_and_the_next_run_loads_each_row_once(
    project: Path, children: list[subprocess.Popen[Any]]
) -> None:
    (project / "slow").write_text("yes", encoding="utf-8")
    assert _run_job(project, children, time_out=True) == [("record_timeout", False)]
    # the scheduled job keeps the only execution record: the sync process made none
    assert _child_records(project) == []
    if sys.platform != "win32":
        # the sync process unwound and recorded why in its own history entry
        from dango.utils.sync_history import load_sync_history

        assert load_sync_history(project, "slow", limit=1)[0]["status"] == "interrupted"
    _run_again(project, children)


def test_a_killed_sync_leaves_the_next_run_with_each_row_once(
    project: Path, children: list[subprocess.Popen[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # the extract ignores the stop signal, as a source stuck in a long call would
    (project / "slow").write_text("yes", encoding="utf-8")
    (project / "swallow").write_text("yes", encoding="utf-8")
    with contextlib.suppress(ModuleNotFoundError):
        monkeypatch.setattr(importlib.import_module(STOP_MODULE), "STOP_GRACE_SECONDS", 1.0)
    assert _run_job(project, children, time_out=True) == [("record_timeout", False)]
    # Windows has no SIGKILL: terminate() ends the process at once with exit code 1
    assert children[0].returncode == (1 if sys.platform == "win32" else -signal.SIGKILL)
    (project / "swallow").unlink()
    _run_again(project, children)
