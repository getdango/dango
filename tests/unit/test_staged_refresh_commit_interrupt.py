"""tests/unit/test_staged_refresh_commit_interrupt.py

V4-1, review H1: a Ctrl+C or stop signal during the staged ``--full-refresh`` swap's ``COMMIT``
reaches Dango as DuckDB's ``RuntimeError("Query interrupted")`` (an ``Exception``), and DuckDB may
have committed by then. Whether it did is decided by the transaction (a ROLLBACK succeeds only while
it is open), never assumed: when no transaction is open, the stop on plain syncs stays, the result
never says the data was not touched, and a Ctrl+C stays an interrupt. Real dlt pipelines, a real
DuckDB warehouse, and real SIGINTs in a child process.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

import dango.ingestion.dlt_runner as dr
from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE, MARKER
from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, sync
from tests.factories.failure_cases import QUIET_ENV, REPO_ROOT
from tests.factories.refresh_cursor_runs import events

pytestmark = pytest.mark.unit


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


def _stopped(runner: DltPipelineRunner) -> bool:
    return (runner._pipeline_dir("ev") / MARKER).exists()


def _flat(text: str) -> str:
    return " ".join(text.split())


class _CommitRaises:
    """The swap's connection: COMMIT raises *error*, after running (*commits*) or instead of it."""

    def __init__(self, con: Any, error: BaseException, commits: bool) -> None:
        self._con, self._error, self._commits = con, error, commits

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql == "COMMIT":
            if self._commits:
                self._con.execute(sql, *args, **kwargs)
            raise self._error
        return self._con.execute(sql, *args, **kwargs)


def _commit_raises(error: BaseException, *, commits: bool) -> Any:
    real = dr._connect_with_lock_retry

    def connect(path: Any, source: str, op: str, **kw: Any) -> Any:
        con = real(path, source, op, **kw)
        return _CommitRaises(con, error, commits) if op == "fullrefresh-staging-swap" else con

    return patch.object(dr, "_connect_with_lock_retry", connect)


def _query_interrupted() -> RuntimeError:
    """What DuckDB raises when a Ctrl+C lands during a statement (its cause the interrupt)."""
    try:
        try:
            raise KeyboardInterrupt
        except KeyboardInterrupt as stop:
            raise RuntimeError("Query interrupted") from stop
    except RuntimeError as error:
        return error


def _refused_then_repaired(runner: DltPipelineRunner, method: str) -> None:
    refused = sync(runner, method, "ev", events(6))
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert _ids(runner) == [1, 2, 3, 4, 5]  # nothing stored twice
    assert sync(runner, method, "ev", events(6), full_refresh=True)["status"] == "success"
    assert not _stopped(runner)
    assert sync(runner, method, "ev", events(7))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.parametrize("method", METHODS)
def test_a_ctrl_c_that_duckdb_reports_after_committing_keeps_the_stop(
    tmp_path: Path, method: str
) -> None:
    runner = _runner(tmp_path, method)
    with _commit_raises(_query_interrupted(), commits=True), pytest.raises(KeyboardInterrupt):
        sync(runner, method, "ev", events(5), full_refresh=True)
    assert _ids(runner) == [1, 2, 3, 4, 5] and _stopped(runner)
    _refused_then_repaired(runner, method)


def test_a_commit_that_failed_after_committing_never_says_untouched(tmp_path: Path) -> None:
    runner = _runner(tmp_path, "native")
    with _commit_raises(duckdb.IOException("fsync failed"), commits=True):
        result = sync(runner, "native", "ev", events(5), full_refresh=True)
    text = _flat(result["error"])
    assert result["status"] == "failed" and "never touched" not in text
    assert result.get("error_type") != EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert "while it committed the replaced tables" in text and "may already hold" in text
    assert "Run `dango sync ev --full-refresh` again" in text
    assert _stopped(runner)
    _refused_then_repaired(runner, "native")


@pytest.mark.parametrize("method", METHODS)
def test_a_commit_that_failed_with_the_transaction_open_lifts_the_stop(
    tmp_path: Path, method: str
) -> None:
    runner = _runner(tmp_path, method)
    with _commit_raises(duckdb.IOException("disk full"), commits=False):
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    assert result["status"] == "failed" and "never touched" in result["error"]
    assert _ids(runner) == [1, 2, 3, 4] and not _stopped(runner)
    assert sync(runner, method, "ev", events(6))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6]


def _sigint_in_child(root: Path, method: str, delay_ms: int) -> str:
    env = {**os.environ, **QUIET_ENV, "PYTHONUTF8": "1"}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
    done = subprocess.run(  # our own interpreter and module, fixed arguments
        [
            sys.executable,
            "-m",
            "tests.factories.swap_sigint_child",
            str(root),
            method,
            str(delay_ms),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    return (done.stdout.strip().splitlines() or [""])[-1] + done.stderr[-300:]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal timing")
@pytest.mark.parametrize("delay_ms", [0, 1, 2, 3, 4, 6, 8, 12])
def test_a_real_sigint_during_commit_never_lets_a_plain_sync_store_rows_twice(
    tmp_path: Path, delay_ms: int
) -> None:
    """Wherever the signal lands, the outcome is one of two: nothing replaced and no stop, or the
    stop kept (whether DuckDB committed or not), so the next plain sync never loads rows twice."""
    root = tmp_path / "project"
    runner = _runner(root, "dlt")
    outcome = _sigint_in_child(root, "dlt", delay_ms)
    if _stopped(runner):
        refused = sync(runner, "dlt", "ev", events(6))
        assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE, (outcome, refused)
        assert _ids(runner) in ([1, 2, 3, 4], [1, 2, 3, 4, 5])
    else:
        assert _ids(runner) in ([1, 2, 3, 4], [1, 2, 3, 4, 5]), outcome
        assert sync(runner, "dlt", "ev", events(6))["status"] == "success"
        assert _ids(runner) == [1, 2, 3, 4, 5, 6], outcome
