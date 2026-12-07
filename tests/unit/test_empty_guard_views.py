"""tests/unit/test_empty_guard_views.py

A view someone made by hand in a source's raw schema does not take part in the empty-replace count.
"""

from __future__ import annotations

from typing import Any

import dlt
import duckdb
import pytest

from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, count, ids, resource, sync

NAME = "rep"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch, tmp_path):
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def replace_source(rows: list[dict[str, Any]]) -> Any:
    @dlt.source(name="single")
    def _src():
        yield resource("t", rows, "replace")

    return _src()


def seeded_with_a_broken_view(tmp_path, method) -> DltPipelineRunner:
    """5 rows in the replace table `t`, plus a view whose table was dropped (reading it fails)."""
    runner = DltPipelineRunner(tmp_path)
    first = sync(runner, method, NAME, replace_source([{"id": i} for i in range(1, 6)]))
    assert first["status"] == "success", first.get("error")
    con = duckdb.connect(str(runner.duckdb_path))
    try:
        con.execute(f"CREATE TABLE raw_{NAME}.helper AS SELECT 1 AS id")
        con.execute(f"CREATE VIEW raw_{NAME}.my_view AS SELECT * FROM raw_{NAME}.helper")
        con.execute(f"DROP TABLE raw_{NAME}.helper")
        with pytest.raises(duckdb.Error):
            con.execute(f"SELECT COUNT(*) FROM raw_{NAME}.my_view").fetchall()
    finally:
        con.close()
    return runner


@pytest.mark.unit
@pytest.mark.parametrize("method", METHODS)
class TestBrokenView:
    def test_rows_still_load(self, tmp_path, method):
        runner = seeded_with_a_broken_view(tmp_path, method)
        result = sync(runner, method, NAME, replace_source([{"id": 7}]))
        assert result["status"] == "success", result.get("error")
        assert ids(runner, NAME, "t") == [7]

    def test_empty_result_is_still_refused(self, tmp_path, method):
        runner = seeded_with_a_broken_view(tmp_path, method)
        result = sync(runner, method, NAME, replace_source([]))
        assert result["status"] == "failed", result
        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
        assert "t: 5 rows" in result["error"]
        assert count(runner, NAME, "t") == 5
