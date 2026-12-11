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


def _sync_target(command: list[str]) -> str | None:
    """The source a `dango sync` command line names, None for a sync of every source."""
    after = command[command.index("sync") + 1 :]
    return after[0] if after else None


@pytest.mark.unit
class TestBusyRerun:
    def test_a_refused_source_is_waited_for_and_said_so(self, tmp_path: Path, capsys) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch.object(watcher_runner, "_run_with_limit", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
            callback({"files": ["b.csv"]})

        assert timer.call_count == 1  # coalesced: two refusals, one waiting timer
        out = capsys.readouterr().out
        assert "orders" in out and "synced once" in out

    def test_only_the_refused_source_is_synced_again_after_its_lock_is_free(
        self, tmp_path: Path
    ) -> None:
        from dango.ingestion.source_lock import source_sync_lock

        callback = _file_callback(tmp_path)
        with (
            patch.object(watcher_runner, "_run_with_limit", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
        check = timer.call_args.args[1]

        with source_sync_lock(tmp_path, "orders") as busy:  # orders is still syncing
            assert busy is None
            with (
                patch.object(watcher_runner, "_run_with_limit", return_value=_done(0)) as run,
                patch("threading.Timer"),
            ):
                check()
            assert run.call_count == 0  # nothing runs while it is locked, and no sync of "users"

        with (
            patch.object(watcher_runner, "_run_with_limit", return_value=_done(0)) as run,
            patch("threading.Timer") as t2,
        ):
            check()
        assert [_sync_target(c.args[1]) for c in run.call_args_list] == ["orders"]
        assert t2.call_count == 0  # nothing is waiting any more: no further runs

    def test_a_source_refused_again_on_its_own_run_waits_again(self, tmp_path: Path) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch.object(watcher_runner, "_run_with_limit", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
            check = timer.call_args.args[1]
            check()
        assert timer.call_count == 2

    def test_another_failure_is_not_queued(self, tmp_path: Path) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch.object(
                watcher_runner,
                "_run_with_limit",
                return_value=_done(1, "Sync failed: bad credentials"),
            ),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
        assert timer.call_count == 0

    def test_a_later_sync_that_was_not_refused_drops_the_wait(self, tmp_path: Path) -> None:
        callback = _file_callback(tmp_path)
        with (
            patch.object(watcher_runner, "_run_with_limit", return_value=_done(1, BUSY_OUTPUT)),
            patch("threading.Timer") as timer,
        ):
            callback({"files": ["a.csv"]})
        waiting = timer.return_value

        with patch.object(watcher_runner, "_run_with_limit", return_value=_done(0)):
            callback({"files": ["c.csv"]})
        waiting.cancel.assert_called()

    def test_the_refused_names_are_read_from_the_printed_reason(self) -> None:
        printed = " ".join(BUSY_OUTPUT.split())
        assert watcher_runner._refused_sources(printed) == ["orders"]
        assert watcher_runner._refused_sources("Sync failed: bad credentials") == []
