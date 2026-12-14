"""tests/unit/test_aborted_partial_load_text.py

B05: a load where one table's job fails terminally after another table's rows were committed. dlt
aborts the package (it is never retried), and no saved position is right for a plain sync, so Dango
stops plain syncs of the source until `--full-refresh` (`ingestion/aborted_load.py`). The failure
text must say that, not "Run the same command again to finish it". Real dlt pipelines against a
local DuckDB; the terminal failure is a CHECK constraint DuckDB enforces at load time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import dlt
import duckdb
import pytest
from dlt.load.exceptions import LoadClientJobFailed
from dlt.pipeline.exceptions import PipelineStepFailed

from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.utils.dlt_error_text import PARTIAL_TEXT, rewrite_dlt_advice
from tests.factories.empty_guard_runs import METHODS, sync

pytestmark = pytest.mark.unit

_OLD_ADVICE = "Run the same command again to finish it."


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def _source(n: int, bad: bool = False) -> Any:
    @dlt.resource(name="a", write_disposition="append")
    def a(updated_at: Any = dlt.sources.incremental("updated_at", initial_value=0)) -> Any:
        for i in range(1, n + 1):
            yield {"id": i, "updated_at": i}

    @dlt.resource(name="b", write_disposition="append", columns={"x": {"data_type": "bigint"}})
    def b() -> Any:
        yield {"id": n, "x": -1 if bad else n}

    @dlt.source(name="ev")
    def s() -> Any:
        return a, b

    return s()


def _add_check_constraint(runner: DltPipelineRunner) -> None:
    """Rebuild raw_ev.b with CHECK (x >= 0): a row with x < 0 then fails at load time."""
    con = duckdb.connect(str(runner.duckdb_path))
    try:
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'raw_ev' AND table_name = 'b' ORDER BY ordinal_position"
        ).fetchall()
        con.execute("CREATE TABLE raw_ev.b_old AS SELECT * FROM raw_ev.b")
        con.execute("DROP TABLE raw_ev.b")
        defs = ", ".join(f'"{c}" {t}' + (" CHECK (x >= 0)" if c == "x" else "") for c, t in cols)
        con.execute(f"CREATE TABLE raw_ev.b ({defs})")
        con.execute("INSERT INTO raw_ev.b SELECT * FROM raw_ev.b_old")
        con.execute("DROP TABLE raw_ev.b_old")
    finally:
        con.close()


def _ids(runner: DltPipelineRunner) -> list[int]:
    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        return sorted(r[0] for r in con.execute("SELECT id FROM raw_ev.a").fetchall())
    finally:
        con.close()


def _failed_run(tmp_path: Path, method: str) -> tuple[DltPipelineRunner, PipelineStepFailed]:
    (tmp_path / "data").mkdir(exist_ok=True)
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, "ev", _source(3))["status"] == "success"
    _add_check_constraint(runner)
    with pytest.raises(PipelineStepFailed) as raised:
        sync(runner, method, "ev", _source(5, bad=True))
    return runner, raised.value


@pytest.mark.parametrize("method", METHODS)
def test_an_aborted_partial_load_says_plain_syncs_stop_until_a_full_refresh(
    tmp_path: Path, method: str
) -> None:
    runner, error = _failed_run(tmp_path, method)
    assert _ids(runner) == [1, 2, 3, 4, 5]  # table a was committed before b failed
    text = " ".join(runner._failure_text(error, "ev").split())

    assert _OLD_ADVICE not in text
    assert "failed for good" in text
    assert "carry the load_id named above (column _dlt_load_id)" in text
    assert "Fix the cause above before the next sync of 'ev'." in text
    assert "Dango stops plain syncs of 'ev' and says why" in text
    assert "`dango sync ev --full-refresh` then reloads every table" in text
    assert "Constraint Error" in text  # the cause stays


@pytest.mark.parametrize("method", METHODS)
def test_what_the_text_says_happens(tmp_path: Path, method: str) -> None:
    """The behaviour behind the text: the next plain sync is stopped (it would load table a's
    committed rows again), and the full refresh the text names reloads it exactly."""
    runner, _error = _failed_run(tmp_path, method)
    refused = sync(runner, method, "ev", _source(6))
    assert refused["status"] == "failed" and refused["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert _ids(runner) == [1, 2, 3, 4, 5]
    assert sync(runner, method, "ev", _source(6), full_refresh=True)["status"] == "success"
    assert _ids(runner) == [1, 2, 3, 4, 5, 6]


def test_a_partial_load_that_dlt_keeps_still_says_to_run_it_again() -> None:
    """A package dlt keeps (not aborted) is finished by the next run: the old advice is right."""
    text = (
        "Pipeline execution failed at `step=load` with exception:\n\nboom\n"
        "WARNING: package `123.4` is partially loaded. Data in destination could be modified."
    )
    rewritten = rewrite_dlt_advice(text, "ev")
    assert PARTIAL_TEXT in rewritten
    assert "failed for good" not in rewritten


def test_dlt_still_words_an_aborted_package_this_way() -> None:
    """The aborted wording is matched as dlt writes it; a dlt upgrade that changes it fails here."""
    error = LoadClientJobFailed("123.4", "b.abc.insert_values.gz", "boom", RuntimeError("boom"))
    text = f"{error}\nWARNING: package `123.4` is partially loaded. Data in destination ..."
    assert "failed for good" in rewrite_dlt_advice(text, "ev")


def test_without_a_source_name_the_command_has_a_placeholder() -> None:
    error = LoadClientJobFailed("123.4", "b.abc.insert_values.gz", "boom", RuntimeError("boom"))
    text = f"{error}\nWARNING: package `123.4` is partially loaded. Data in destination ..."
    rewritten = rewrite_dlt_advice(text)
    assert "`dango sync <source> --full-refresh`" in rewritten
    assert "before the next sync of the source." in rewritten
    assert "Dango stops plain syncs of the source" in rewritten


def test_a_failed_staged_refresh_never_gets_the_aborted_text() -> None:
    """``kept=False``: the staged refresh discards its staging pipeline and swaps nothing in, so
    the aborted-load text (a stop on plain syncs) does not apply there."""
    error = LoadClientJobFailed("123.4", "b.abc.insert_values.gz", "boom", RuntimeError("boom"))
    text = f"{error}\nWARNING: package `123.4` is partially loaded. Data in destination ..."
    rewritten = rewrite_dlt_advice(text, "ev", kept=False)
    assert "Dango stops plain syncs" not in rewritten
    assert "failed for good" not in rewritten
