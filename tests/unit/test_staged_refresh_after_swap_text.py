"""tests/unit/test_staged_refresh_after_swap_text.py

B06: a staged --full-refresh whose swap committed, after which something failed before (or after)
the new sync position was saved. The live tables are the refreshed ones, so the result must not
say "the existing destination data was never touched" nor be tagged as untouched, and when the
position was not saved it must say to run the full refresh again; until then plain syncs are
refused (V4-1: a plain sync would load rows twice). Real dlt pipelines against a local DuckDB; the failure is injected at
that one point.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

import dango.ingestion.dlt_runner as dr
from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, sync
from tests.factories.refresh_cursor_runs import events

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)


def _runner(tmp_path: Path, method: str) -> DltPipelineRunner:
    (tmp_path / ".dango").mkdir()
    (tmp_path / "data").mkdir()
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, "ev", events(4))["status"] == "success"
    return runner


def _ids(runner: DltPipelineRunner) -> list[int]:
    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        return sorted(x[0] for x in con.execute("SELECT id FROM raw_ev.events").fetchall())
    finally:
        con.close()


def _activity(root: Path) -> list[dict[str, Any]]:
    path = root / ".dango" / "logs" / "activity.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _flat(text: str) -> str:
    return " ".join(text.split())


class _CloseFails:
    """The swap's connection: it committed, then closing it fails."""

    def __init__(self, con: Any) -> None:
        self._con = con

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def close(self) -> None:
        self._con.close()
        raise OSError("disk went away right after the swap committed")


def _close_fails_after_swap() -> Any:
    real = dr._connect_with_lock_retry

    def connect(path: Any, source: str, op: str, **kw: Any) -> Any:
        con = real(path, source, op, **kw)
        return _CloseFails(con) if op == "fullrefresh-staging-swap" else con

    return patch.object(dr, "_connect_with_lock_retry", connect)


@pytest.mark.parametrize("method", METHODS)
def test_a_failure_after_the_swap_does_not_say_never_touched(tmp_path: Path, method: str) -> None:
    runner = _runner(tmp_path, method)
    with _close_fails_after_swap():
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    assert result["status"] == "failed"
    text = _flat(result["error"])
    assert "never touched" not in text
    assert result.get("error_type") is None  # not "untouched": downstream models are stale
    assert "The full refresh of 'ev' replaced its tables, but then failed before it saved" in text
    assert "disk went away right after the swap committed" in text
    assert (
        "Run `dango sync ev --full-refresh` again: until it finishes, plain syncs are refused"
        in text
    )
    assert _ids(runner) == [1, 2, 3, 4, 5]  # the refreshed data is in place


@pytest.mark.parametrize("method", METHODS)
def test_what_the_text_says_happens_and_its_way_out(tmp_path: Path, method: str) -> None:
    """A plain sync is refused (it would load rows twice); the full refresh it names puts things
    right."""
    runner = _runner(tmp_path, method)
    with _close_fails_after_swap():
        sync(runner, method, "ev", events(5), full_refresh=True)
    refused = sync(runner, method, "ev", events(6))
    assert refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert _ids(runner) == [1, 2, 3, 4, 5]
    assert sync(runner, method, "ev", events(6), full_refresh=True)["status"] == "success"
    assert sync(runner, method, "ev", events(7))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.parametrize("method", METHODS)
def test_a_failure_before_the_swap_still_says_never_touched(tmp_path: Path, method: str) -> None:
    """Control: the "never touched" text stays right where it is right."""
    runner = _runner(tmp_path, method)
    with patch.object(
        DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("staging load failed")
    ):
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    assert "never touched" in result["error"]
    assert result["error_type"] == dr.EMPTY_REPLACE_PROTECTION_ERROR_TYPE
    assert _ids(runner) == [1, 2, 3, 4]


@pytest.mark.parametrize("method", METHODS)
def test_a_position_that_cannot_be_saved_is_written_to_the_activity_log(
    tmp_path: Path, method: str
) -> None:
    """A scheduled or web refresh shows no console: the warning must reach the activity log."""
    runner = _runner(tmp_path, method)
    with patch.object(dr, "adopt_staged_state", side_effect=PermissionError("state.json locked")):
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    assert result["status"] == "success"
    logged = [e for e in _activity(runner.project_root) if "could not save" in str(e)]
    assert logged and logged[0]["level"] == "warning"
    assert (
        "Run `dango sync ev --full-refresh` again: until it finishes, plain syncs are refused"
        in _flat(logged[0]["message"])
    )


@pytest.mark.parametrize("method", METHODS)
def test_an_interrupt_after_the_swap_says_what_to_run(
    tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _runner(tmp_path, method)
    capsys.readouterr()
    with (
        patch.object(dr, "adopt_staged_state", side_effect=KeyboardInterrupt()),
        pytest.raises(KeyboardInterrupt),
    ):
        sync(runner, method, "ev", events(5), full_refresh=True)
    out = _flat(capsys.readouterr().out)
    assert "Stopped after the full refresh of 'ev' replaced its tables" in out
    assert (
        "Run `dango sync ev --full-refresh` again: until it finishes, plain syncs are refused"
        in out
    )


@pytest.mark.parametrize("method", METHODS)
def test_a_failure_after_the_position_was_saved_says_so(tmp_path: Path, method: str) -> None:
    """Swap and position both done: nothing to run again, but still not "never touched"."""
    runner = _runner(tmp_path, method)
    with patch.object(
        DltPipelineRunner, "_drop_stale_pending_packages", side_effect=OSError("late failure")
    ):
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    text = _flat(result["error"])
    assert "replaced its tables and saved the new sync position, then failed" in text
    assert "late failure" in text
    assert "again: until it finishes" not in text
    assert "never touched" not in text
    assert sync(runner, method, "ev", events(6))["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6]


@pytest.mark.parametrize("method", METHODS)
def test_a_failure_after_a_position_that_could_not_be_saved_says_to_run_it_again(
    tmp_path: Path, method: str
) -> None:
    runner = _runner(tmp_path, method)
    with (
        patch.object(dr, "adopt_staged_state", side_effect=PermissionError("state.json locked")),
        patch.object(
            DltPipelineRunner, "_drop_stale_pending_packages", side_effect=OSError("late failure")
        ),
    ):
        result = sync(runner, method, "ev", events(5), full_refresh=True)
    text = _flat(result["error"])
    assert "but then failed before it saved the new sync position" in text
    assert (
        "Run `dango sync ev --full-refresh` again: until it finishes, plain syncs are refused"
        in text
    )


@pytest.mark.parametrize("method", METHODS)
def test_an_interrupt_before_the_swap_gets_no_such_note(
    tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _runner(tmp_path, method)
    capsys.readouterr()
    with (
        patch.object(DltPipelineRunner, "_load_with_lock", side_effect=KeyboardInterrupt()),
        pytest.raises(KeyboardInterrupt),
    ):
        sync(runner, method, "ev", events(5), full_refresh=True)
    assert "replaced its tables" not in capsys.readouterr().out
    assert _ids(runner) == [1, 2, 3, 4]
