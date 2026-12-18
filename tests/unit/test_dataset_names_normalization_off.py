"""tests/unit/test_dataset_names_normalization_off.py

With dlt's dataset-name normalization turned off (`enable_dataset_name_normalization = false`), dlt
writes `raw-dash` as `raw-dash`: a staged `--full-refresh`, the row counts and the empty-replace
guard must use that schema, not the default rewrite (`raw_dash`). Real dlt + DuckDB, both sync
methods.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.empty_guard_runs import sync
from tests.factories.refresh_cursor_runs import events, source

pytestmark = pytest.mark.unit

# (id, method, source name, configured dataset_name or None, the schema dlt writes)
CASES = [
    ("native-hyphen", "native", "ev", "raw-dash", "raw-dash"),
    ("native-mixed-case", "native", "ev", "Raw_Custom", "Raw_Custom"),
    ("native-trailing-underscore", "native", "ev", "x_", "x_"),
    ("dlt-trailing-underscore", "dlt", "ev_", None, "raw_ev_"),
]


@pytest.fixture(autouse=True)
def _normalization_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    monkeypatch.setenv("DESTINATION__DUCKDB__ENABLE_DATASET_NAME_NORMALIZATION", "false")


def run(
    runner: DltPipelineRunner, case: tuple[Any, ...], src: Any, **kwargs: Any
) -> dict[str, Any]:
    _id, method, name, dataset, _written = case
    native = {"dataset_name": dataset} if dataset else None
    return sync(runner, method, name, src, native=native, **kwargs)


def query(runner: DltPipelineRunner, sql: str) -> list[Any]:
    con = duckdb.connect(str(runner.duckdb_path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def ids_in(runner: DltPipelineRunner, schema: str, table: str = "events") -> list[int]:
    return sorted(r[0] for r in query(runner, f'SELECT id FROM "{schema}"."{table}"'))


def schemas(runner: DltPipelineRunner) -> list[str]:
    rows = query(runner, "SELECT schema_name FROM information_schema.schemata")
    return sorted(
        s
        for (s,) in rows
        if s not in ("information_schema", "main", "pg_catalog", "temp", "system")
    )


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
class TestWithNormalizationOff:
    def test_dlt_really_writes_the_name_as_configured(
        self, tmp_path: Path, case: tuple[Any, ...]
    ) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert run(runner, case, source(events(5)))["status"] == "success"
        assert schemas(runner) == [case[4]]

    def test_the_refresh_and_the_next_sync_leave_exact_rows_in_that_schema(
        self, tmp_path: Path, case: tuple[Any, ...]
    ) -> None:
        written = case[4]
        runner = DltPipelineRunner(tmp_path)
        assert run(runner, case, source(events(5)))["status"] == "success"

        refreshed = run(runner, case, source(events(8)), full_refresh=True)
        assert refreshed["status"] == "success", refreshed.get("error")
        assert ids_in(runner, written) == upto(8)
        assert schemas(runner) == [written]  # no second copy under the rewritten name

        assert run(runner, case, source(events(10)))["status"] == "success"
        assert ids_in(runner, written) == upto(10)
        assert schemas(runner) == [written]

    def test_the_empty_replace_guard_still_blocks_a_sync_with_no_rows(
        self, tmp_path: Path, case: tuple[Any, ...]
    ) -> None:
        written = case[4]
        runner = DltPipelineRunner(tmp_path)
        replace = events(5, disposition="replace", incremental=False)
        assert run(runner, case, source(replace))["status"] == "success"

        blocked = run(runner, case, source(events(0, disposition="replace", incremental=False)))

        assert blocked["status"] == "failed"
        assert blocked["error_type"] == EMPTY_REPLACE_PROTECTION_ERROR_TYPE
        assert ids_in(runner, written) == upto(5)

    def test_a_refresh_with_no_rows_is_blocked_and_nothing_changes(
        self, tmp_path: Path, case: tuple[Any, ...]
    ) -> None:
        written = case[4]
        runner = DltPipelineRunner(tmp_path)
        assert run(runner, case, source(events(5)))["status"] == "success"

        blocked = run(runner, case, source(events(0)), full_refresh=True)

        assert blocked["status"] == "failed"
        assert "staged 0 rows" in blocked["error"]
        assert ids_in(runner, written) == upto(5)
