"""tests/unit/test_staged_refresh_swap_stop.py

V4-1: a staged ``--full-refresh`` stops plain syncs (``dango_aborted_load.json``) from just before its
swap until the real pipeline's position matches the swapped-in tables. A hard kill anywhere in that
window (SIGKILL, or Windows' TerminateProcess at a timeout) then leaves a refusal whose text is true
and whose way out (the full refresh again) works, never a plain sync that stores rows twice. A swap
that did not commit puts the stop back as it was, so it never traps a user. Real dlt pipelines and a
real DuckDB warehouse; kills in a child process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

import dango.ingestion.dlt_runner as dr
from dango.ingestion import aborted_load, refresh_stop
from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE, MARKER, AbortedLoad
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, sync
from tests.factories.failure_cases import QUIET_ENV, REPO_ROOT
from tests.factories.failure_injection import KILL_EXIT_CODE
from tests.factories.refresh_cursor_runs import events

pytestmark = pytest.mark.unit

B05 = AbortedLoad(load_ids=("1700000000.1",), doubled=("events",), missing=(), reread=True)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)


def _runner(root: Path, method: str) -> DltPipelineRunner:
    (root / ".dango").mkdir(parents=True)
    (root / "data").mkdir()
    runner = DltPipelineRunner(root)
    assert sync(runner, method, "ev", events(4))["status"] == "success"
    return runner


def _ids(runner: DltPipelineRunner) -> list[int]:
    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        return sorted(x[0] for x in con.execute("SELECT id FROM raw_ev.events").fetchall())
    finally:
        con.close()


def _flat(text: str) -> str:
    return " ".join(text.split())


def _marker(runner: DltPipelineRunner) -> Path:
    return runner._pipeline_dir("ev") / MARKER


def _kill_in_child(root: Path, method: str, point: str) -> None:
    env = {**os.environ, **QUIET_ENV, "PYTHONUTF8": "1"}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
    done = subprocess.run(  # our own interpreter and module, fixed arguments
        [sys.executable, "-m", "tests.factories.swap_kill_child", str(root), method, point],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    assert done.returncode == KILL_EXIT_CODE, done.stdout[-2000:] + done.stderr[-2000:]


# --- a hard kill in the window -------------------------------------------------------------------

KILLS = [
    ("dlt", "commit", "local"),
    ("native", "commit", "local"),
    ("native", "commit", "server"),
    ("dlt", "save", "local"),
    ("native", "save", "server"),
    ("dlt", "drop", "local"),
    ("native", "clear", "local"),
]


@pytest.mark.parametrize(("method", "point", "layout"), KILLS)
def test_a_kill_after_the_swap_stops_plain_syncs_until_the_refresh_is_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, point: str, layout: str
) -> None:
    root = tmp_path / "project"
    if layout == "server":  # an operator's DLT_DATA_DIR, as on a Dango server
        monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    runner = _runner(root, method)
    _kill_in_child(root, method, point)
    marker = _marker(runner)
    assert marker.exists()
    if layout == "server":
        assert marker.is_relative_to(tmp_path / "dlt_data")
    # the refreshed rows are in (ids 1..5), whatever the saved position says
    assert _ids(runner) == [1, 2, 3, 4, 5]

    refused = sync(runner, method, "ev", events(6))
    assert refused["status"] == "failed"
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    text = _flat(refused["error"])
    assert "Plain syncs of 'ev' are stopped: a full refresh of it did not finish" in text
    assert "Run `dango sync ev --full-refresh` again" in text
    assert str(marker) in text  # the file named is the real one, in this layout
    assert _ids(runner) == [1, 2, 3, 4, 5]  # nothing loaded twice

    # The way out the text names works; the staging folder the kill left is cleaned up
    staging = marker.parent.parent / "ev_fullrefresh_staging"
    assert staging.exists()
    assert sync(runner, method, "ev", events(6), full_refresh=True)["status"] == "success"
    assert not marker.exists() and not staging.exists()
    assert sync(runner, method, "ev", events(7))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6, 7]


# --- a swap that did not commit puts the stop back ----------------------------------------------


def _fails(error: BaseException) -> Any:
    def replace_table(*_args: Any, **_kwargs: Any) -> None:
        raise error

    return patch.object(dr, "replace_table", replace_table)


@pytest.mark.parametrize("method", METHODS)
def test_an_error_inside_the_swap_leaves_no_stop(tmp_path: Path, method: str) -> None:
    runner = _runner(tmp_path, method)
    with _fails(duckdb.IOException("disk error in the swap")):
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    assert result["status"] == "failed" and "never touched" in result["error"]
    assert not _marker(runner).exists()
    assert sync(runner, method, "ev", events(6))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6]


def test_an_interrupt_inside_the_swap_leaves_no_stop(tmp_path: Path) -> None:
    runner = _runner(tmp_path, "dlt")
    with _fails(KeyboardInterrupt()), pytest.raises(KeyboardInterrupt):
        sync(runner, "dlt", "ev", events(5), full_refresh=True)
    assert not _marker(runner).exists()
    assert _ids(runner) == [1, 2, 3, 4]
    assert sync(runner, "dlt", "ev", events(6))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6]


def test_a_failed_swap_puts_an_earlier_stop_back_as_it_was(tmp_path: Path) -> None:
    """A refresh run to repair an aborted load (B05) that fails in its swap keeps that stop."""
    runner = _runner(tmp_path, "native")
    aborted_load.write_marker(runner._pipeline_dir("ev"), B05)
    before = aborted_load.read_marker(runner._pipeline_dir("ev"))
    with _fails(duckdb.IOException("disk error in the swap")):
        sync(runner, "native", "ev", events(5), full_refresh=True)
    assert aborted_load.read_marker(runner._pipeline_dir("ev")) == before
    refused = sync(runner, "native", "ev", events(6))
    assert "an earlier sync's load failed for good" in _flat(refused["error"])


def test_a_refusal_inside_the_swap_leaves_no_stop(tmp_path: Path) -> None:
    """The shared-table check inside the swap transaction refuses: nothing replaced, no stop."""
    runner = _runner(tmp_path, "dlt")
    real = DltPipelineRunner._shared_table_refusal
    calls: list[int] = []

    def refusal(self: DltPipelineRunner, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            return real(self, *args, **kwargs)
        return {"status": "failed", "source": "ev", "error": "shared now", "rows_loaded": 0}

    with patch.object(DltPipelineRunner, "_shared_table_refusal", refusal):
        result = sync(runner, "dlt", "ev", events(5), full_refresh=True)
    assert result["error"] == "shared now" and len(calls) == 2
    assert not _marker(runner).exists()
    assert sync(runner, "dlt", "ev", events(6))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6]


class _InterruptedAfterCommit:
    """The swap's connection: COMMIT goes through, then Ctrl+C arrives before Python returns."""

    def __init__(self, con: Any) -> None:
        self._con = con

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        result = self._con.execute(sql, *args, **kwargs)
        if sql == "COMMIT":
            raise KeyboardInterrupt
        return result


def test_an_interrupt_during_commit_keeps_the_stop(tmp_path: Path) -> None:
    """Whether DuckDB committed cannot be told from the interrupt: the stop stays (here it did)."""
    runner = _runner(tmp_path, "dlt")
    real = dr._connect_with_lock_retry

    def connect(path: Any, source: str, op: str, **kw: Any) -> Any:
        con = real(path, source, op, **kw)
        return _InterruptedAfterCommit(con) if op == "fullrefresh-staging-swap" else con

    with patch.object(dr, "_connect_with_lock_retry", connect), pytest.raises(KeyboardInterrupt):
        sync(runner, "dlt", "ev", events(5), full_refresh=True)
    assert _ids(runner) == [1, 2, 3, 4, 5]
    assert sync(runner, "dlt", "ev", events(6))["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert _ids(runner) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", METHODS)
def test_a_stop_that_cannot_be_written_replaces_no_table(tmp_path: Path, method: str) -> None:
    runner = _runner(tmp_path, method)
    failing = patch.object(aborted_load, "write_text_atomic", side_effect=OSError(28, "disk full"))
    with failing:
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    text = _flat(result["error"])
    assert result["status"] == "failed" and "never touched" in text
    assert f"{_marker(runner)} could not be written (OSError)" in text
    assert "run the full refresh again" in text
    assert result["error_type"] == dr.EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert _ids(runner) == [1, 2, 3, 4]
    assert not _marker(runner).exists()
    assert not (runner._pipeline_dir("ev").parent / "ev_fullrefresh_staging").exists()
    assert sync(runner, method, "ev", events(6))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("method", METHODS)
def test_a_position_that_cannot_be_saved_keeps_plain_syncs_stopped(
    tmp_path: Path, method: str
) -> None:
    runner = _runner(tmp_path, method)
    with patch.object(dr, "adopt_staged_state", side_effect=PermissionError("state.json locked")):
        sync(runner, method, "ev", events(5), full_refresh=True)
    refused = sync(runner, method, "ev", events(6))
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert _ids(runner) == [1, 2, 3, 4, 5]
    assert sync(runner, method, "ev", events(6), full_refresh=True)["status"] == "success"
    assert sync(runner, method, "ev", events(7))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6, 7]


# --- the hot path and odd markers ---------------------------------------------------------------


def test_a_finished_refresh_leaves_no_stop_and_says_nothing_about_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _runner(tmp_path, "dlt")
    capsys.readouterr()
    assert sync(runner, "dlt", "ev", events(5), full_refresh=True)["status"] == "success"
    assert not _marker(runner).exists()
    assert "run again" not in capsys.readouterr().out


def test_a_refresh_after_an_aborted_load_says_plain_syncs_run_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _runner(tmp_path, "dlt")
    aborted_load.write_marker(runner._pipeline_dir("ev"), B05)
    capsys.readouterr()
    assert sync(runner, "dlt", "ev", events(5), full_refresh=True)["status"] == "success"
    assert not _marker(runner).exists()
    assert "Plain syncs of 'ev' run again" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
def test_a_linked_marker_is_replaced_never_written_through(tmp_path: Path) -> None:
    runner = _runner(tmp_path, "dlt")
    target = tmp_path / "users_file.json"
    target.write_text(json.dumps({"load_ids": ["1700000000.1"], "missing": ["events"]}))
    _marker(runner).symlink_to(target)
    with _fails(duckdb.IOException("disk error in the swap")):
        sync(runner, "dlt", "ev", events(5), full_refresh=True)
    assert json.loads(target.read_text()) == {"load_ids": ["1700000000.1"], "missing": ["events"]}
    # the stop is still there (put back as a file of its own), with the same content
    assert not _marker(runner).is_symlink()
    assert aborted_load.read_marker(runner._pipeline_dir("ev")) == json.loads(target.read_text())


def test_an_unreadable_earlier_stop_is_left_as_it_is(tmp_path: Path) -> None:
    runner = _runner(tmp_path, "dlt")
    _marker(runner).write_text("not json {")
    with _fails(duckdb.IOException("disk error in the swap")):
        sync(runner, "dlt", "ev", events(5), full_refresh=True)
    assert _marker(runner).read_text() == "not json {"
    assert sync(runner, "dlt", "ev", events(5), full_refresh=True)["status"] == "success"
    assert not _marker(runner).exists()


@pytest.mark.parametrize(
    "content",
    # huge: a valid object padded past 64 KiB (the bounded read alone would still parse it)
    [b'{"full_refresh": true}' + b" " * (64 * 1024), b"[1, 2]", b"\xff\xfe", b""],
    ids=["huge", "not-an-object", "not-utf8", "empty"],
)
def test_an_odd_marker_reads_as_unreadable(tmp_path: Path, content: bytes) -> None:
    (tmp_path / MARKER).write_bytes(content)
    assert aborted_load.read_marker(tmp_path) == {}
    assert "cannot be read" in _flat(aborted_load.refusal_text("ev", tmp_path) or "")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX only")
def test_a_fifo_or_device_marker_never_hangs(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / MARKER)
    assert aborted_load.read_marker(tmp_path) == {}
    other = tmp_path / "other"
    other.mkdir()
    (other / MARKER).symlink_to("/dev/zero")
    assert aborted_load.read_marker(other) == {}


# --- the refusal text ---------------------------------------------------------------------------


def test_the_refusal_after_a_stopped_refresh(tmp_path: Path) -> None:
    refresh_stop.stop_for_refresh(tmp_path)
    text = _flat(aborted_load.refusal_text("ev", tmp_path) or "")
    assert text.startswith("Plain syncs of 'ev' are stopped: a full refresh of it did not finish")
    assert "may already hold the refreshed rows while the saved sync position" in text
    assert "Run `dango sync ev --full-refresh` again: it reloads" in text
    assert f"delete {tmp_path / MARKER}; if that full refresh had replaced the tables" in text
    assert "(not known)" not in text and "earlier load" not in text


def test_the_refusal_after_a_stopped_refresh_of_an_aborted_load_names_both(tmp_path: Path) -> None:
    aborted_load.write_marker(tmp_path, B05)
    refresh_stop.stop_for_refresh(tmp_path)
    text = _flat(aborted_load.refusal_text("ev", tmp_path) or "")
    assert "a full refresh of it did not finish" in text
    assert "already stopped by an earlier load: Load 1700000000.1" in text
    assert "if that full refresh had replaced the tables" in text


def test_the_refusal_after_a_stopped_refresh_of_a_shared_pipeline(tmp_path: Path) -> None:
    refresh_stop.stop_for_refresh(tmp_path)
    text = _flat(aborted_load.refusal_text("ev", tmp_path, ["other"]) or "")
    assert "a full refresh of it did not finish" in text
    assert "give each source its own pipeline_name" in text
    assert "if that full refresh had replaced the tables" in text
