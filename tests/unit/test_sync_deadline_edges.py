"""tests/unit/test_sync_deadline_edges.py

Edges of the starter-enforced sync limit, found by the WP-127 review (r1).

- a sync that finished just before its limit is a finished sync, and its own row is kept;
- a multi-source schedule gives each source the time left, and none starts after the deadline;
- the web and first-sync-after-deploy starters pass their limit;
- a failed launch closes the first-sync row;
- a watcher sync that exited is judged by its exit, with no unbounded wait for its output;
- a remote sync is limited on the server by `timeout`, which stops the sync's whole process group.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dango.platform import sync_process, sync_stop
from dango.platform.scheduling import jobs
from tests.unit.test_schedule_history_api import _create_db
from tests.unit.test_sync_deadline import MINUTE, FakeClock, Started, _alive, _env

pytestmark = pytest.mark.unit

WEB_LIMIT_SECONDS = 60 * 60


@pytest.fixture
def procs(tmp_path: Path) -> Iterator[Started]:
    record = Started(tmp_path)
    yield record
    record.cleanup()


@pytest.fixture
def quick_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_stop, "STOP_GRACE_SECONDS", 2.0)
    monkeypatch.setattr(sync_stop, "_DESCENDANT_WAIT_SECONDS", 1.0)


def _rows(db_path: Path) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "select schedule_name, status, coalesce(error, '') from execution_history order by id"
        ).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# F1: a sync that finished in the last poll interval before the limit is finished
# ---------------------------------------------------------------------------

# A stand-in sync that does what a successful sync does at its end, then exits.
FINISHES = textwrap.dedent(
    """
    import sys
    from datetime import datetime, timezone
    from pathlib import Path

    from dango.platform.scheduling.history import record_completion
    from dango.platform.scheduling.sync_trigger import _write_status
    from dango.utils.sync_history import save_sync_history_entry

    root, sync_id, record_id, db = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    save_sync_history_entry(
        root,
        "src1",
        {"timestamp": datetime.now(tz=timezone.utc).isoformat(), "status": "success",
         "rows_processed": 3},
    )
    if record_id != "-":
        record_completion(Path(db), int(record_id))
    _write_status(root / ".dango" / "state", sync_id=sync_id, phase="completed", status="success")
    """
)


def _finishing_child(root: Path, sync_id: str, record_id: Any, db_path: Path) -> Any:
    script = root / "finishes.py"
    script.write_text(FINISHES, encoding="utf-8")
    argv = [sys.executable, str(script), str(root), sync_id, str(record_id or "-"), str(db_path)]
    child = subprocess.Popen(argv, env=_env())
    assert child.wait(60) == 0
    return child


def test_a_web_sync_that_finished_just_before_its_limit_is_a_success(tmp_path: Path) -> None:
    from dango.platform.sync_deadline import run_web_sync

    root = tmp_path
    (root / ".dango" / "state").mkdir(parents=True)
    db_path = _create_db(root / ".dango")
    passed: list[Any] = []

    def launch(*_args: Any, **kwargs: Any) -> Any:
        return _finishing_child(root, "q1", kwargs["record_id"], db_path), "q1", None

    real_poll = sync_process.poll_sync_status

    async def last_interval(*args: Any, **kwargs: Any) -> Any:
        passed.append(kwargs.get("max_poll_time"))
        # the first look comes after the limit: the sync finished within that last interval
        kwargs.update(max_poll_time=0.5, poll_interval=1.0)
        return await real_poll(*args, **kwargs)

    ws = MagicMock()
    ws.broadcast = AsyncMock()
    with (
        patch("dango.platform.sync_process.launch_sync_subprocess", launch),
        patch("dango.platform.sync_process.poll_sync_status", last_interval),
        patch("dango.web.routes.websocket.ws_manager", ws),
        patch("dango.platform.sync_stop.request_stop") as stop,
    ):
        error = asyncio.run(run_web_sync(root, "src1", "initial_sync"))

    assert passed == [WEB_LIMIT_SECONDS]
    assert error is None
    stop.assert_not_called()
    assert [status for _name, status, _error in _rows(db_path)] == ["success"]
    from dango.utils.sync_history import load_sync_history

    assert [e["status"] for e in load_sync_history(root, "src1")] == ["success"]


def test_the_scheduler_poller_reports_a_sync_that_finished_as_finished(tmp_path: Path) -> None:
    root = tmp_path
    (root / ".dango" / "state").mkdir(parents=True)
    child = _finishing_child(root, "q2", None, root / "none.db")
    with patch("dango.platform.sync_stop.request_stop") as stop:
        success, result = sync_process.poll_sync_status_blocking(
            root, child, "src1", sync_id="q2", poll_interval=1.0, max_poll_time=0.5
        )
    assert success is True
    assert not (result or {}).get("timed_out")
    stop.assert_not_called()


def test_a_row_the_sync_closed_itself_is_not_overwritten(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from dango.platform.scheduling.history import record_completion, record_start
    from dango.platform.sync_deadline import record_stopped_sync

    (tmp_path / ".dango").mkdir()
    db_path = _create_db(tmp_path / ".dango")
    record_id = record_start(db_path, "ui", sources=["src1"])
    record_completion(db_path, record_id)

    record_stopped_sync(tmp_path, ["src1"], "LIMIT", datetime.now(tz=timezone.utc), record_id)

    assert _rows(db_path) == [("ui", "success", "")]


# ---------------------------------------------------------------------------
# F3: a schedule with several sources shares one deadline
# ---------------------------------------------------------------------------


class Source:
    """A fake sync of one source: reports *outcome* after *minutes*, and exits *linger* minutes
    later (or when it is stopped)."""

    def __init__(self, clock: FakeClock, minutes: float, outcome: str, linger: float) -> None:
        self.clock = clock
        self.reports_at = clock.now + minutes * MINUTE
        self.exits_at = self.reports_at + linger * MINUTE
        self.outcome = outcome
        self.stopped_at: float | None = None
        self.process = MagicMock()  # a MagicMock pid: psutil refuses it, nothing real is touched
        self.process.poll.side_effect = lambda: 0 if clock.now >= self.exits_at else None
        self.process.terminate.side_effect = self._stop
        self.process.kill.side_effect = self._stop

    def _stop(self) -> None:
        if self.stopped_at is None:
            self.stopped_at = self.clock.now
        self.exits_at = min(self.exits_at, self.clock.now)

    def status(self) -> dict[str, Any]:
        if self.stopped_at is None and self.clock.now >= self.reports_at:
            if self.outcome == "completed":
                return {"phase": "completed", "rows_loaded": 3}
            return {"phase": "failed", "error": "source said no", "status": "failed"}
        return {"phase": "data_load"}


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    for module_name in (
        "dango.platform.sync_process",
        "dango.platform.sync_stop",
        "dango.platform.scheduling.jobs",
        "dango.platform.sync_deadline",
    ):
        module = __import__(module_name, fromlist=["time"])
        monkeypatch.setattr(module, "time", fake, raising=False)
    return fake


def _schedule(
    root: Path, clock: FakeClock, plan: dict[str, tuple[float, str, float]], limit: int
) -> tuple[list[str], dict[str, Source], list[str]]:
    """Run one schedule over the sources in *plan* (name: minutes, outcome, linger)."""
    (root / ".dango" / "state").mkdir(parents=True, exist_ok=True)
    launched: list[str] = []
    syncs: dict[str, Source] = {}
    records: list[str] = []

    def launch(_root: Any, sources: list[str], **_kw: Any) -> Any:
        name = sources[0]
        launched.append(name)
        syncs[name] = Source(clock, *plan[name])
        return syncs[name].process, name, None

    def status(_root: Any, sync_id: str | None = None) -> Any:
        return syncs[str(sync_id)].status()

    def record(_root: Any, _name: Any, _record_id: Any, action: str, **_kw: Any) -> None:
        records.append(action)

    config = MagicMock()

    def source(name: str) -> Any:
        found = MagicMock()
        found.name = name
        return found

    config.sources.get_source.side_effect = source
    previous = jobs._scheduler_service
    jobs._scheduler_service = None
    try:
        with (
            patch("dango.platform.notifications.webhook.load_notification_config"),
            patch("dango.platform.notifications.webhook.WebhookSender"),
            patch("dango.config.helpers.load_config", return_value=config),
            patch("dango.platform.sync_process.launch_sync_subprocess", launch),
            patch("dango.platform.sync_process.read_sync_status", status),
            patch("dango.platform.scheduling.jobs._broadcast"),
            patch("dango.platform.scheduling.jobs._notify"),
            patch("dango.platform.scheduling.jobs._log_execution_event"),
            patch("dango.platform.scheduling.jobs._check_freshness"),
            patch("dango.platform.scheduling.jobs._try_record_start", return_value=7),
            patch("dango.platform.scheduling.jobs._try_finish_record", record),
        ):
            jobs.run_scheduled_sync(
                "hourly",
                list(plan),
                project_root=str(root),
                skip_dbt=True,
                _timeout_minutes=limit,
            )
    finally:
        jobs._scheduler_service = previous
    return launched, syncs, records


class TestScheduleSharesOneDeadline:
    def test_each_source_gets_the_time_left_not_the_whole_limit(
        self, tmp_path: Path, fake_clock: FakeClock
    ) -> None:
        start = fake_clock.now
        plan = {"s1": (20, "completed", 0), "s2": (30, "completed", 0), "s3": (5, "completed", 0)}
        launched, syncs, records = _schedule(tmp_path, fake_clock, plan, limit=40)

        assert launched == ["s1", "s2"]  # s3 never starts: the deadline passed during s2
        stopped = syncs["s2"].stopped_at
        assert stopped is not None, "s2 had the whole limit again, past the schedule's deadline"
        assert 40 * MINUTE <= stopped - start < 41 * MINUTE
        assert records == ["record_timeout"]

    def test_no_source_starts_after_the_deadline(
        self, tmp_path: Path, fake_clock: FakeClock
    ) -> None:
        # s1 reports a failure just before the deadline and takes its time to exit: by the time
        # it has ended, the deadline has passed
        plan = {"s1": (39.9, "failed", 2), "s2": (1, "completed", 0)}
        launched, _syncs, records = _schedule(tmp_path, fake_clock, plan, limit=40)

        assert launched == ["s1"]
        assert records == ["record_timeout"]


# ---------------------------------------------------------------------------
# F4: the web starters pass their limit
# ---------------------------------------------------------------------------


def test_a_sync_started_from_the_web_ui_is_polled_with_the_web_limit(tmp_path: Path) -> None:
    from dango.web.routes import sync as sync_route

    (tmp_path / ".dango" / "state").mkdir(parents=True)
    _create_db(tmp_path / ".dango")
    poll = AsyncMock(return_value=(True, {"phase": "completed"}))
    ws = MagicMock()
    ws.broadcast = AsyncMock()
    with (
        patch.object(sync_route, "get_project_root", return_value=tmp_path),
        patch.object(sync_route, "ws_manager", ws),
        patch.object(sync_route, "append_log_entry"),
        patch(
            "dango.platform.sync_process.launch_sync_subprocess",
            return_value=(MagicMock(), "w1", None),
        ),
        patch("dango.platform.sync_process.poll_sync_status", poll),
    ):
        asyncio.run(sync_route.run_sync_task("src1", False, None, None))
    assert poll.call_args.kwargs["max_poll_time"] == WEB_LIMIT_SECONDS


# ---------------------------------------------------------------------------
# F7: a failed launch closes the first-sync row
# ---------------------------------------------------------------------------


def test_a_first_sync_that_could_not_start_closes_its_row(tmp_path: Path) -> None:
    from dango.platform.sync_deadline import run_web_sync

    (tmp_path / ".dango" / "state").mkdir(parents=True)
    db_path = _create_db(tmp_path / ".dango")
    with (
        patch(
            "dango.platform.sync_process.launch_sync_subprocess",
            side_effect=OSError("No space left on device"),
        ),
        pytest.raises(OSError),
    ):
        asyncio.run(run_web_sync(tmp_path, "src1", "initial_sync"))
    assert _rows(db_path) == [("initial_sync", "failed", "No space left on device")]


# ---------------------------------------------------------------------------
# F5: the watcher judges a sync by its exit, and never waits on its output without a bound
# ---------------------------------------------------------------------------

# A stand-in `dango sync` that succeeds at once but leaves a detached helper holding its output.
EXITS_LEAVES_HELPER = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path

    root = Path.cwd()
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            (root / "helper.pid").write_text(str(os.getpid()), encoding="utf-8")
            time.sleep(30)
            os._exit(0)
        os._exit(0)
    print("Sync completed")
    sys.stdout.flush()
    """
)


@pytest.mark.skipif(sys.platform == "win32", reason="fork/setsid stand-in (POSIX)")
def test_a_watcher_sync_that_exited_is_judged_by_its_exit_without_waiting_on_a_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dango.platform.local import watcher_runner

    root = tmp_path
    package = root / "dango" / "cli"
    package.mkdir(parents=True)
    (root / "dango" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "main.py").write_text(EXITS_LEAVES_HELPER, encoding="utf-8")
    monkeypatch.setattr(watcher_runner, "SYNC_LIMIT_SECONDS", 2)
    try:
        began = time.monotonic()
        ok = watcher_runner.run_sync_command(root)
        took = time.monotonic() - began
    finally:
        helper = root / "helper.pid"
        if helper.exists():  # the helper our own stand-in started
            try:
                os.kill(int(helper.read_text(encoding="utf-8")), signal.SIGKILL)
            except ProcessLookupError:
                pass
    assert ok is True, "a sync that exited 0 was reported as stopped at the limit"
    assert took < 20, f"the watcher waited {took:.0f}s on a pipe a helper kept open"


# ---------------------------------------------------------------------------
# F2: a remote sync is limited on the server, and the limit stops its whole process group
# ---------------------------------------------------------------------------

IGNORES_TERM = textwrap.dedent(
    """
    import signal, subprocess, sys, time
    from pathlib import Path

    root = Path(sys.argv[1])
    signal.signal(signal.SIGTERM, lambda *_: (root / "term").write_text("x", encoding="utf-8"))
    grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    (root / "grandchild.pid").write_text(str(grand.pid), encoding="utf-8")
    (root / "ready").write_text("yes", encoding="utf-8")
    end = time.time() + 120
    while time.time() < end:
        time.sleep(0.1)
    """
)


def test_the_server_limit_is_the_web_limit_with_the_stop_grace() -> None:
    from dango.platform.sync_deadline import server_limit_prefix

    assert server_limit_prefix() == "timeout --kill-after=60 3600"


def test_a_remote_client_waits_longer_than_the_server_limit() -> None:
    """An equal wait gives up first (the server's clock starts later): "outcome unknown"."""
    from dango.platform.sync_deadline import client_wait_seconds, server_limit_prefix

    _, kill_after, limit = server_limit_prefix().split()
    assert client_wait_seconds() > int(limit) + int(kill_after.split("=")[1])


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("timeout") is None,
    reason="the server limit uses coreutils timeout (Linux servers)",
)
def test_the_server_limit_stops_the_whole_process_group(tmp_path: Path, procs: Started) -> None:
    from dango.platform.sync_deadline import server_limit_prefix

    script = tmp_path / "ignores_term.py"
    script.write_text(IGNORES_TERM, encoding="utf-8")
    command = (
        f"{server_limit_prefix(limit_seconds=3, kill_after=2)} {sys.executable} {script} {tmp_path}"
    )
    began = time.monotonic()
    run = subprocess.run(["sh", "-c", command], env=_env(), timeout=60)
    grand = procs.grandchild()
    assert run.returncode == 137, run.returncode  # killed after the grace: timeout says 128+9
    assert (tmp_path / "term").exists(), "the stop signal never reached the sync"
    assert grand is not None and not _alive(grand), "the sync's child process was left running"
    assert time.monotonic() - began < 30
