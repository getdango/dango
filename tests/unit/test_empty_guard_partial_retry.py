"""tests/unit/test_empty_guard_partial_retry.py

The registry method's retry without a failing resource must not empty a replace table: real dlt + DuckDB.
"""

from __future__ import annotations

from typing import Any

import dlt
import pytest

from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.duckdb_holder import writing_elsewhere
from tests.factories.empty_guard_runs import count, ids, sync

NAME = "pair"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch, tmp_path):
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def pair_source(t_rows: list[dict[str, Any]], broken_fails: bool) -> Any:
    """A replace table `t` next to a resource `broken` that can fail (the retry then leaves it out).

    The retry runs only when the error text names the resource in a form
    `_identify_failing_resource` reads ("Error in <name>:"); dlt's own wording puts the name in
    backticks, which it does not read.
    """

    @dlt.resource(name="t", write_disposition="replace")
    def t():
        yield from t_rows

    @dlt.resource(name="broken", write_disposition="replace")
    def broken():
        if broken_fails:
            raise RuntimeError("Error in broken: upstream API error")
        yield {"id": 1}

    @dlt.source(name="pair")
    def _src():
        return t, broken

    return _src()


def seeded(tmp_path) -> DltPipelineRunner:
    """A runner whose first sync loaded 5 rows into `t` and 1 into `broken`."""
    runner = DltPipelineRunner(tmp_path)
    first = sync(runner, "dlt", NAME, pair_source([{"id": i} for i in range(1, 6)], False))
    assert first["status"] == "success", first.get("error")
    assert count(runner, NAME, "t") == 5
    return runner


@pytest.mark.unit
class TestRetryWithoutTheFailingResource:
    def test_empty_replace_table_is_refused_and_rows_kept(self, tmp_path):
        runner = seeded(tmp_path)
        result = sync(runner, "dlt", NAME, pair_source([], True))

        assert result["status"] == "failed", result
        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
        assert "t: 5 rows" in result["error"]
        assert count(runner, NAME, "t") == 5
        assert count(runner, NAME, "broken") == 1

    def test_rows_still_load(self, tmp_path):
        runner = seeded(tmp_path)
        result = sync(runner, "dlt", NAME, pair_source([{"id": 7}], True))

        assert result["status"] == "partial", result.get("error")
        assert result["failed_resources"] == ["broken"]
        assert ids(runner, NAME, "t") == [7]
        assert count(runner, NAME, "broken") == 1

    def test_allow_empty_replace_still_empties(self, tmp_path):
        runner = seeded(tmp_path)
        result = sync(runner, "dlt", NAME, pair_source([], True), allow_empty_replace=True)

        assert result["status"] == "partial", result.get("error")
        assert count(runner, NAME, "t") == 0

    def test_refused_when_the_count_cannot_be_read(self, tmp_path):
        """Another process holds the warehouse for writing, without the dbt lock."""
        runner = seeded(tmp_path)
        with writing_elsewhere(tmp_path, dbt_lock=False):
            result = sync(runner, "dlt", NAME, pair_source([{"id": 7}], True))

        assert result["status"] == "failed", result
        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
        assert "could not read how many rows" in result["error"].lower()
        assert count(runner, NAME, "t") == 5

    def test_a_refused_retry_drops_its_own_package(self, tmp_path):
        """The retry's package is this run's by the load ids the retry's extract made."""
        runner = seeded(tmp_path)
        result = sync(runner, "dlt", NAME, pair_source([], True))

        assert result["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
        pipeline = dlt.attach(NAME)
        assert not pipeline.list_extracted_load_packages()
        assert not pipeline.list_normalized_load_packages()
        assert sync(runner, "dlt", NAME, pair_source([{"id": 8}], False))["status"] == "success"
        assert ids(runner, NAME, "t") == [8]
