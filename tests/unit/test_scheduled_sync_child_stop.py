"""tests/unit/test_scheduled_sync_child_stop.py

A scheduled sync that ends as timed out, cancelled or failed leaves no sync process running.
"""

from __future__ import annotations

import contextlib
import importlib
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import psutil
import pytest

import dango
from dango.exceptions import JobCancelledError, JobTimeoutError
from dango.platform import sync_process
from dango.platform.scheduling import jobs
from dango.platform.scheduling.resilience import _raise_in_thread
from dango.utils.dbt_lock import DbtLock

pytestmark = pytest.mark.unit

# A stand-in sync process: a real process with the behaviour named by its argument.
CHILD = textwrap.dedent(
    """
    import os, signal, subprocess, sys, time
    from pathlib import Path

    root, mode = Path(sys.argv[1]), sys.argv[2]

    def status(phase):
        from dango.platform.scheduling.sync_trigger import _write_status

        _write_status(root / ".dango" / "state", sync_id="t1", phase=phase, error="boom")

    def note_signal(signum, frame):
        with open(root / "signals", "a", encoding="utf-8") as handle:
            handle.write("x")

    if mode in ("ignore", "metabase"):
        signal.signal(signal.SIGTERM, note_signal)
    if mode == "grandchild":
        grand = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        (root / "grandchild.pid").write_text(str(grand.pid), encoding="utf-8")
    if mode == "stubborn_grandchild":
        code = (
            "import signal, sys, time; from pathlib import Path;"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            "Path(sys.argv[1]).write_text('yes', encoding='utf-8'); time.sleep(60)"
        )
        ignoring = root / "grandchild.ignoring"
        grand = subprocess.Popen([sys.executable, "-c", code, str(ignoring)])
        (root / "grandchild.pid").write_text(str(grand.pid), encoding="utf-8")
        while not ignoring.exists():
            time.sleep(0.05)
    if mode == "lock":
        from dango.utils.dbt_lock import DbtLock

        signal.signal(signal.SIGTERM, note_signal)
        lock = DbtLock(root, source="sync", operation="load:src1")
        lock.acquire(timeout=0)
    if mode == "metabase":
        from unittest.mock import MagicMock

        import dango.platform.compose_exec as compose_exec
        from dango.platform.common import metabase_lifecycle

        compose_exec.run_compose = MagicMock(return_value=MagicMock(returncode=0))
        metabase_lifecycle.time.sleep = lambda seconds: None
        assert metabase_lifecycle.stop_metabase_for_writes(root)
    if mode == "failed_then_exit":
        status("failed")
    if mode == "failed_and_stuck":
        signal.signal(signal.SIGTERM, note_signal)
        status("failed")
    if mode == "completed_then_exit":
        status("completed")
    (root / "ready").write_text("ready", encoding="utf-8")
    if mode.endswith("_then_exit"):
        time.sleep(4)  # still running when the poller first reads the status (2 s)
        (root / "ended_by_itself").write_text("yes", encoding="utf-8")
        sys.exit(0)
    end = time.time() + 60
    while time.time() < end:
        time.sleep(0.1)
    """
)


def _alive(pid: int) -> bool:
    """True while *pid* (a process this test started) runs; a zombie counts as ended."""
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


class Job:
    """One scheduled sync run against a real stand-in process."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.children: list[subprocess.Popen[bytes]] = []
        self.records: list[tuple[str, bool, bool]] = []  # action, child ran, grandchild ran
        self.inject: type[BaseException] | None = None
        self.inject_after = 0.5

    def _grandchild(self) -> int | None:
        path = self.root / "grandchild.pid"
        return int(path.read_text(encoding="utf-8")) if path.exists() else None

    def _record(self, _root: Any, _name: Any, _record_id: Any, action: str, **_kw: Any) -> None:
        grand = self._grandchild()
        self.records.append(
            (
                action,
                any(child.poll() is None for child in self.children),
                grand is not None and _alive(grand),
            )
        )

    def run(self, mode: str, poll: Any = None) -> None:
        script = self.root / "child.py"
        script.write_text(CHILD, encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(dango.__file__).resolve().parents[1])
        env["DANGO_CLOUD_MODE"] = "true"
        thread_id = threading.get_ident()
        timers: list[threading.Timer] = []

        def launch(*_args: Any, **_kwargs: Any) -> tuple[subprocess.Popen[bytes], str, None]:
            child = subprocess.Popen(
                [sys.executable, str(script), str(self.root), mode], cwd=str(self.root), env=env
            )
            self.children.append(child)
            deadline = time.time() + 30
            while not (self.root / "ready").exists():
                assert child.poll() is None and time.time() < deadline, "stand-in did not start"
                time.sleep(0.05)
            if self.inject is not None:
                # the same injection the scheduler's timeout timer uses
                timer = threading.Timer(
                    self.inject_after, _raise_in_thread, args=(thread_id, self.inject)
                )
                timers.append(timer)
                timer.start()
            return child, "t1", None

        config = MagicMock()
        source = MagicMock()
        source.name = "src1"
        config.sources.get_source.return_value = source
        previous = jobs._scheduler_service
        jobs._scheduler_service = None
        patches = [
            patch("dango.platform.notifications.webhook.load_notification_config"),
            patch("dango.platform.notifications.webhook.WebhookSender"),
            patch("dango.config.helpers.load_config", return_value=config),
            patch("dango.platform.sync_process.launch_sync_subprocess", launch),
            patch("dango.platform.scheduling.jobs._broadcast"),
            patch("dango.platform.scheduling.jobs._notify"),
            patch("dango.platform.scheduling.jobs._log_execution_event"),
            patch("dango.platform.scheduling.jobs._try_record_start", return_value=7),
            patch("dango.platform.scheduling.jobs._try_finish_record", self._record),
        ]
        if poll is not None:
            patches.append(patch("dango.platform.sync_process.poll_sync_status_blocking", poll))
        try:
            for item in patches:
                item.start()
            jobs.run_scheduled_sync("hourly", ["src1"], project_root=str(self.root), skip_dbt=True)
        finally:
            for timer in timers:
                timer.cancel()
            patch.stopall()
            jobs._scheduler_service = previous

    def cleanup(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
                child.wait(10)
        grand = self._grandchild()
        if grand is not None and _alive(grand):
            psutil.Process(grand).kill()

    def signals(self) -> int:
        path = self.root / "signals"
        return len(path.read_text(encoding="utf-8")) if path.exists() else 0


@pytest.fixture
def job(tmp_path: Path) -> Iterator[Job]:
    (tmp_path / ".dango" / "state").mkdir(parents=True)
    runner = Job(tmp_path)
    yield runner
    runner.cleanup()


@pytest.fixture(autouse=True)
def short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seconds instead of a minute. Without the module (old code) the tests fail on behaviour."""
    try:
        module = importlib.import_module("dango.platform.sync_stop")
    except ModuleNotFoundError:
        return
    monkeypatch.setattr(module, "STOP_GRACE_SECONDS", 4.0)
    monkeypatch.setattr(module, "SELF_EXIT_SECONDS", 4.0)
    monkeypatch.setattr(module, "_DESCENDANT_WAIT_SECONDS", 1.0)


def _raising(exc: BaseException) -> Any:
    def poll(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return poll


class TestStoppedBeforeTheJobIsRecorded:
    def test_timeout_stops_the_sync_and_its_child_processes(self, job: Job) -> None:
        job.inject = JobTimeoutError
        job.run("grandchild")
        assert job.records == [("record_timeout", False, False)]
        # ended by the graceful signal, not by a forced kill (Windows has no catchable signal:
        # terminate() ends the process at once with exit code 1)
        expected = 1 if sys.platform == "win32" else -signal.SIGTERM
        assert job.children[0].returncode == expected

    def test_a_grandchild_that_ignores_the_signal_is_killed(self, job: Job) -> None:
        job.inject = JobTimeoutError
        job.run("stubborn_grandchild")
        assert job.records == [("record_timeout", False, False)]

    @pytest.mark.parametrize(
        ("error", "action"),
        [
            (JobCancelledError("cancelled"), "record_cancellation"),
            (RuntimeError("poll broke"), "record_failure"),
        ],
    )
    def test_cancel_and_error_stop_the_sync(
        self, job: Job, error: BaseException, action: str
    ) -> None:
        job.run("sleep", poll=_raising(error))
        assert job.records == [(action, False, False)]

    def test_a_sync_that_ignores_the_signal_is_killed_and_its_lock_is_free(self, job: Job) -> None:
        job.inject = JobTimeoutError
        job.run("lock")
        assert job.records == [("record_timeout", False, False)]
        assert job.children[0].returncode == -signal.SIGKILL
        assert job.signals() == 1
        lock = DbtLock(job.root, source="test", operation="after kill")
        assert lock.acquire(timeout=0)
        lock.release()

    def test_poll_cap_stops_the_sync_with_one_stop_signal(self, job: Job) -> None:
        real = sync_process.poll_sync_status_blocking

        def capped(*args: Any, **kwargs: Any) -> Any:
            kwargs.update(max_poll_time=0.2, poll_interval=0.2)
            return real(*args, **kwargs)

        job.run("ignore", poll=capped)
        assert job.records == [("record_timeout", False, False)]
        # a second signal would interrupt a load that is finishing its running jobs
        assert job.signals() == 1

    def test_timeout_during_the_stop_still_stops_the_sync(self, job: Job) -> None:
        # the sync reported failure and stays alive: the timer fires while the job waits for it
        job.inject = JobTimeoutError
        job.inject_after = 3.0
        job.run("failed_and_stuck")
        assert job.records == [("record_timeout", False, False)]


class TestSyncsThatEndByThemselvesAreLeftAlone:
    def test_a_failed_sync_may_finish_exiting(self, job: Job) -> None:
        job.run("failed_then_exit")
        assert [record[0] for record in job.records] == ["record_failure"]
        assert job.children[0].wait(10) == 0
        assert (job.root / "ended_by_itself").exists()

    def test_a_completed_sync_is_not_signalled(
        self, job: Job, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # with no wait at all, any attempt to stop it would signal it at once
        with contextlib.suppress(ModuleNotFoundError):
            module = importlib.import_module("dango.platform.sync_stop")
            monkeypatch.setattr(module, "SELF_EXIT_SECONDS", 0.0)
        job.run("completed_then_exit")
        assert [record[0] for record in job.records] == ["record_completion"]
        assert job.children[0].wait(10) == 0
        assert (job.root / "ended_by_itself").exists()


class TestMetabaseStoppedByTheKilledSync:
    def test_it_is_started_again(self, job: Job) -> None:
        job.inject = JobTimeoutError
        with patch("dango.platform.compose_exec.run_compose") as compose:
            compose.return_value = MagicMock(returncode=0)
            job.run("metabase")
        assert [call.args[1:] for call in compose.call_args_list] == [("start", "metabase")]
        assert list((job.root / ".dango" / "state").glob("metabase_stopped_*")) == []

    def test_it_is_left_alone_when_the_sync_did_not_stop_it(self, job: Job) -> None:
        job.inject = JobTimeoutError
        with patch("dango.platform.compose_exec.run_compose") as compose:
            job.run("sleep")
        compose.assert_not_called()
