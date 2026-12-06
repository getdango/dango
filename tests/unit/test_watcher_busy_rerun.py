"""tests/unit/test_watcher_busy_rerun.py

A watcher sync that is refused because the source is already syncing is run again later (one
queued re-run, however many refusals), and the watcher log says so.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dango.platform.local import watcher_runner

BUSY_OUTPUT = (
    "Sync failed for 1 source(s):\n  - orders: Source 'orders' was not synced: a sync of this\n"
    "source is already running (process 4242, started 2026-12-01T10:00:00+00:00). Nothing was\n"
    "loaded or changed.\n"
)


def _done(code: int, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr="")


def _file_callback(tmp_path: Path, debounce: int = 600):
    """Start the watcher's main() against fakes and return the file-change callback."""
    platform = SimpleNamespace(
        auto_sync=True,
        auto_dbt=False,
        debounce_seconds=debounce,
        watch_patterns=["*.csv"],
        watch_directories=[],
    )
    config = SimpleNamespace(platform=platform)
    multi = MagicMock()
    with (
        patch.object(sys, "argv", ["watcher_runner.py", str(tmp_path)]),
        patch("dango.config.ConfigLoader") as loader,
        patch("dango.platform.local.watcher.MultiTargetWatcher", return_value=multi),
        patch("dango.logging.configure_logging"),
        patch("signal.signal"),
        patch("time.sleep", side_effect=KeyboardInterrupt),
    ):
        loader.return_value.load_config.return_value = config
        watcher_runner.main()
    for call in multi.add_watch_target.call_args_list:
        if call.kwargs["name"] == "file_sync":
            return call.kwargs["callback"]
    raise AssertionError("no file_sync target")


@pytest.mark.unit
class TestBusyRerun:
    def test_a_refused_sync_queues_one_rerun_and_says_so(self, tmp_path: Path, capsys) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch("subprocess.run", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
            callback({"files": ["b.csv"]})

        assert timer.call_count == 1  # coalesced: two refusals, one queued re-run
        delay = timer.call_args.args[0]
        assert delay > 0
        assert "re-run" in capsys.readouterr().out.lower()

    def test_the_queued_rerun_runs_the_sync_again(self, tmp_path: Path) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch("subprocess.run", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
        fire = timer.call_args.args[1]

        with patch("subprocess.run", return_value=_done(0)) as run:
            fire()
        assert run.call_count == 1
        assert run.call_args.args[0][-1] == "sync"

    def test_a_rerun_that_is_refused_again_is_queued_again(self, tmp_path: Path) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch("subprocess.run", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
            fire = timer.call_args.args[1]
            fire()
        assert timer.call_count == 2

    def test_another_failure_is_not_queued(self, tmp_path: Path) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch("subprocess.run", return_value=_done(1, "Sync failed: bad credentials")),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
        assert timer.call_count == 0

    def test_a_successful_sync_cancels_the_queued_rerun(self, tmp_path: Path) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch("subprocess.run", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
        queued = timer.return_value

        with patch("subprocess.run", return_value=_done(0)):
            callback({"files": ["c.csv"]})
        queued.cancel.assert_called()
