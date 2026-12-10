"""tests/unit/test_sync_deadline.py

Only the process that started a sync enforces its deadline, and at the deadline it stops the whole
sync process tree. A sync run from a terminal (`dango sync`) has no deadline of its own.
"""

from __future__ import annotations

import asyncio
import os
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

import psutil
import pytest

import dango
from dango.platform import sync_process, sync_stop
from dango.platform.scheduling import jobs
from tests.unit.test_min_free_disk_gb import _disk, _project, _runner, _source
from tests.unit.test_schedule_history_api import _create_db

pytestmark = pytest.mark.unit

MINUTE = 60.0


# ---------------------------------------------------------------------------
# Scheduled syncs: the schedule's own timeout_minutes is the deadline (fake clock)
# ---------------------------------------------------------------------------


class FakeClock:
    """One clock for every module the scheduled path reads the time from; sleeping advances it."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.01)


class FakeSync:
    """A sync process that finishes by itself after *minutes*, or ends when it is stopped."""

    def __init__(self, clock: FakeClock, minutes: float) -> None:
        self.clock = clock
        self.ends_at = clock.now + minutes * MINUTE
        self.stopped_at: float | None = None
        # a MagicMock pid: psutil refuses it, so nothing real is ever looked up or signalled
        self.process = MagicMock()
        self.process.poll.side_effect = self._poll
        self.process.terminate.side_effect = self._stop
        self.process.kill.side_effect = self._stop

    def _poll(self) -> int | None:
        return 0 if self.clock.now >= self.ends_at else None

    def _stop(self) -> None:
        if self.stopped_at is None:
            self.stopped_at = self.clock.now
        self.ends_at = min(self.ends_at, self.clock.now)

    def status(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        if self.stopped_at is None and self.clock.now >= self.ends_at:
            return {"phase": "completed", "rows_loaded": 3}
        return {"phase": "data_load"}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    for module_name in (
        "dango.platform.sync_process",
        "dango.platform.sync_stop",
        "dango.platform.scheduling.jobs",
        "dango.platform.sync_deadline",
    ):
        module = sys.modules.get(module_name)
        if module is None:
            try:
                module = __import__(module_name, fromlist=["time"])
            except ModuleNotFoundError:
                continue
        monkeypatch.setattr(module, "time", fake, raising=False)
    return fake


def _scheduled(root: Path, clock: FakeClock, minutes: float, **kwargs: Any) -> tuple[list, Any]:
    """Run one scheduled sync of a source that needs *minutes*; return (records, fake sync)."""
    (root / ".dango" / "state").mkdir(parents=True, exist_ok=True)
    sync = FakeSync(clock, minutes)
    records: list[str] = []

    def record(_root: Any, _name: Any, _record_id: Any, action: str, **_kw: Any) -> None:
        records.append(action)

    config = MagicMock()
    source = MagicMock()
    source.name = "src1"
    config.sources.get_source.return_value = source
    previous = jobs._scheduler_service
    jobs._scheduler_service = None
    try:
        with (
            patch("dango.platform.notifications.webhook.load_notification_config"),
            patch("dango.platform.notifications.webhook.WebhookSender"),
            patch("dango.config.helpers.load_config", return_value=config),
            patch(
                "dango.platform.sync_process.launch_sync_subprocess",
                return_value=(sync.process, "t1", None),
            ),
            patch("dango.platform.sync_process.read_sync_status", side_effect=sync.status),
            patch("dango.platform.scheduling.jobs._broadcast"),
            patch("dango.platform.scheduling.jobs._notify"),
            patch("dango.platform.scheduling.jobs._log_execution_event"),
            patch("dango.platform.scheduling.jobs._check_freshness"),
            patch("dango.platform.scheduling.jobs._try_record_start", return_value=7),
            patch("dango.platform.scheduling.jobs._try_finish_record", record),
        ):
            jobs.run_scheduled_sync(
                "hourly", ["src1"], project_root=str(root), skip_dbt=True, **kwargs
            )
    finally:
        jobs._scheduler_service = previous
    return records, sync


class TestScheduleDeadline:
    def test_a_longer_timeout_lets_a_long_sync_finish(self, tmp_path: Path, clock: Any) -> None:
        records, sync = _scheduled(tmp_path, clock, 70, _timeout_minutes=120)
        assert records == ["record_completion"]
        assert sync.stopped_at is None

    def test_a_shorter_timeout_stops_the_sync_at_its_deadline(
        self, tmp_path: Path, clock: Any
    ) -> None:
        start = clock.now
        records, sync = _scheduled(tmp_path, clock, 45, _timeout_minutes=30)
        assert records == ["record_timeout"]
        assert sync.stopped_at is not None
        assert 30 * MINUTE <= sync.stopped_at - start < 31 * MINUTE

    def test_without_a_timeout_the_default_hour_applies_and_is_a_timeout(
        self, tmp_path: Path, clock: Any
    ) -> None:
        start = clock.now
        records, sync = _scheduled(tmp_path, clock, 70)
        assert records == ["record_timeout"]
        assert sync.stopped_at is not None
        assert 60 * MINUTE <= sync.stopped_at - start < 61 * MINUTE


# ---------------------------------------------------------------------------
# A terminal sync has no deadline: nothing inside the sync arms a timer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["dlt", "dlt_native"])
def test_a_sync_arms_no_alarm_inside_its_own_process(
    tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    armed: list[Any] = []
    monkeypatch.setattr(signal, "alarm", lambda seconds: armed.append(seconds) or 0, raising=False)
    runner = _runner(_project(tmp_path))
    done = {"status": "success", "rows_loaded": 0}
    method = "_run_dlt_native_source" if kind == "dlt_native" else "_run_dlt_source"
    with (
        _disk(100),
        patch.object(runner, "_check_dependencies", return_value=(True, [])),
        patch.object(runner, method, return_value=done) as dispatched,
        patch("dango.utils.db_health.check_duckdb_health", return_value={"status": "new"}),
        patch("dango.utils.activity_log.log_activity"),
        patch("dango.utils.sync_history.save_sync_history_entry"),
    ):
        result = runner.run_source(_source(kind))
    assert result["status"] == "success"
    dispatched.assert_called_once()
    assert [seconds for seconds in armed if seconds] == []


# ---------------------------------------------------------------------------
# Web syncs: one stated limit; at it the whole sync process tree is stopped
# ---------------------------------------------------------------------------

# A stand-in sync process that ignores SIGTERM and has a child of its own.
STUBBORN = textwrap.dedent(
    """
    import signal, subprocess, sys, time
    from pathlib import Path

    root = Path(sys.argv[1])
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: None)
    grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    (root / "grandchild.pid").write_text(str(grand.pid), encoding="utf-8")
    (root / "ready").write_text("yes", encoding="utf-8")
    end = time.time() + 120
    while time.time() < end:
        time.sleep(0.1)
    """
)


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


class Started:
    """The processes one test started; anything still alive is killed at the end."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.children: list[subprocess.Popen[Any]] = []

    def grandchild(self) -> int | None:
        path = self.root / "grandchild.pid"
        return int(path.read_text(encoding="utf-8")) if path.exists() else None

    def start(self, argv: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        child = subprocess.Popen(argv, **kwargs)
        self.children.append(child)
        deadline = time.time() + 30
        while not (self.root / "ready").exists():
            assert child.poll() is None and time.time() < deadline, "stand-in did not start"
            time.sleep(0.05)
        return child

    def cleanup(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
                child.wait(10)
        grand = self.grandchild()
        if grand is not None and _alive(grand):
            psutil.Process(grand).kill()


@pytest.fixture
def started(tmp_path: Path) -> Iterator[Started]:
    record = Started(tmp_path)
    yield record
    record.cleanup()


@pytest.fixture(autouse=False)
def short_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_stop, "STOP_GRACE_SECONDS", 2.0)
    monkeypatch.setattr(sync_stop, "_DESCENDANT_WAIT_SECONDS", 1.0)


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(dango.__file__).resolve().parents[1])
    return env


def test_web_sync_at_its_limit_stops_the_whole_tree_and_closes_the_row(
    tmp_path: Path, started: Started, short_stop: None
) -> None:
    from dango.web.routes import sync as sync_route

    root = tmp_path
    (root / ".dango" / "state").mkdir(parents=True)
    db_path = _create_db(root / ".dango")
    script = root / "stubborn.py"
    script.write_text(STUBBORN, encoding="utf-8")

    def launch(*_args: Any, **_kwargs: Any) -> Any:
        child = started.start([sys.executable, str(script), str(root)], env=_env())
        return child, "w1", None

    real_poll = sync_process.poll_sync_status

    async def short_poll(*args: Any, **kwargs: Any) -> Any:
        kwargs["max_poll_time"] = 1.0
        kwargs["poll_interval"] = 0.2
        return await real_poll(*args, **kwargs)

    ws = MagicMock()
    ws.broadcast = AsyncMock()
    with (
        patch.object(sync_route, "get_project_root", return_value=root),
        patch.object(sync_route, "ws_manager", ws),
        patch.object(sync_route, "append_log_entry"),
        patch("dango.platform.sync_process.launch_sync_subprocess", launch),
        patch("dango.platform.sync_process.poll_sync_status", short_poll),
        patch("dango.web.routes.websocket.ws_manager", ws),
    ):
        asyncio.run(sync_route.run_sync_task("src1", False, None, None))

    child = started.children[0]
    grand = started.grandchild()
    assert child.poll() is not None, "the sync process outlived the web sync that started it"
    assert grand is not None and not _alive(grand), "its child process was left running"
    conn = sqlite3.connect(db_path)
    try:
        status, error = conn.execute(
            "select status, coalesce(error, '') from execution_history order by id desc limit 1"
        ).fetchone()
    finally:
        conn.close()
    assert status == "failed"
    assert "60-minute limit" in error


# ---------------------------------------------------------------------------
# The first sync after deploy: the web server starts it, so the web limit applies
# ---------------------------------------------------------------------------

# A stand-in sync process that holds the source's sync lock, ignores SIGTERM and has a child.
STUBBORN_LOCKED = textwrap.dedent(
    """
    import signal, subprocess, sys, time
    from pathlib import Path

    from dango.ingestion.source_lock import source_sync_lock

    root = Path(sys.argv[1])
    with source_sync_lock(root, "src1") as busy:
        assert busy is None, busy
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, lambda *_: None)
        grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        (root / "grandchild.pid").write_text(str(grand.pid), encoding="utf-8")
        (root / "ready").write_text("yes", encoding="utf-8")
        end = time.time() + 120
        while time.time() < end:
            time.sleep(0.1)
    """
)


def test_initial_sync_at_its_limit_stops_the_whole_tree_and_records_why(
    tmp_path: Path, started: Started, short_stop: None
) -> None:
    from dango.ingestion.source_lock import source_sync_lock
    from dango.utils.sync_history import load_sync_history
    from dango.web.routes import initial_sync

    root = tmp_path
    (root / ".dango" / "state").mkdir(parents=True)
    db_path = _create_db(root / ".dango")
    script = root / "stubborn_locked.py"
    script.write_text(STUBBORN_LOCKED, encoding="utf-8")

    def launch(*_args: Any, **_kwargs: Any) -> Any:
        child = started.start([sys.executable, str(script), str(root)], env=_env())
        return child, "i1", None

    def in_this_process(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the initial sync ran inside the web server process")

    real_poll = sync_process.poll_sync_status

    async def short_poll(*args: Any, **kwargs: Any) -> Any:
        kwargs["max_poll_time"] = 1.0
        kwargs["poll_interval"] = 0.2
        return await real_poll(*args, **kwargs)

    ws = MagicMock()
    ws.broadcast = AsyncMock()
    config = MagicMock()
    with (
        patch("dango.config.helpers.load_config", return_value=config),
        patch("dango.ingestion.run_sync", in_this_process),
        patch("dango.platform.sync_process.launch_sync_subprocess", launch),
        patch("dango.platform.sync_process.poll_sync_status", short_poll),
        patch("dango.web.routes.websocket.ws_manager", ws),
        pytest.raises(Exception) as raised,
    ):
        asyncio.run(initial_sync._sync_single_source(root, "src1"))

    assert started.children, "no sync process was started: the sync ran in the web server"
    assert "60-minute limit" in str(raised.value)
    child = started.children[0]
    grand = started.grandchild()
    assert child.poll() is not None, "the sync process outlived the initial sync that started it"
    assert grand is not None and not _alive(grand), "its child process was left running"
    with source_sync_lock(root, "src1") as busy:
        assert busy is None, "the source's sync lock was left held"
    newest = load_sync_history(root, "src1", limit=1)
    assert newest and newest[0]["status"] == "failed"
    assert "60-minute limit" in newest[0]["error_message"]
    conn = sqlite3.connect(db_path)
    try:
        status, error = conn.execute(
            "select status, coalesce(error, '') from execution_history order by id desc limit 1"
        ).fetchone()
    finally:
        conn.close()
    assert status == "failed"
    assert "60-minute limit" in error


# ---------------------------------------------------------------------------
# File watcher syncs: its limit stops the sync gracefully, with its children
# ---------------------------------------------------------------------------

STAND_IN_MAIN = textwrap.dedent(
    """
    import signal, subprocess, sys, time
    from pathlib import Path

    root = Path.cwd()
    if hasattr(signal, "SIGTERM"):
        signal.signal(
            signal.SIGTERM,
            lambda *_: (root / "signals").open("a", encoding="utf-8").write("x"),
        )
    grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    (root / "grandchild.pid").write_text(str(grand.pid), encoding="utf-8")
    (root / "ready").write_text("yes", encoding="utf-8")
    end = time.time() + 120
    while time.time() < end:
        time.sleep(0.1)
    """
)


def test_watcher_sync_at_its_limit_stops_the_whole_tree(
    tmp_path: Path, started: Started, short_stop: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dango.platform.local import watcher_runner

    root = tmp_path
    # `python -m dango.cli.main` run in the project folder finds this stand-in first
    package = root / "dango" / "cli"
    package.mkdir(parents=True)
    (root / "dango" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "main.py").write_text(STAND_IN_MAIN, encoding="utf-8")

    real_run = subprocess.run
    real_popen = subprocess.Popen

    def short_run(*args: Any, **kwargs: Any) -> Any:
        kwargs["timeout"] = 3
        return real_run(*args, **kwargs)

    def tracked(*args: Any, **kwargs: Any) -> Any:
        child = real_popen(*args, **kwargs)
        started.children.append(child)
        return child

    monkeypatch.setattr(watcher_runner, "SYNC_LIMIT_SECONDS", 3, raising=False)
    monkeypatch.setattr(subprocess, "run", short_run)
    monkeypatch.setattr(subprocess, "Popen", tracked)
    ok = watcher_runner.run_sync_command(root)

    assert ok is False
    grand = started.grandchild()
    assert grand is not None and not _alive(grand), "the sync's child process was left running"
    if sys.platform != "win32":
        # stopped with the stop signal first (a graceful stop), not killed outright
        assert (root / "signals").exists()
