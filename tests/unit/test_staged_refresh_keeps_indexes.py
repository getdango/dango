"""tests/unit/test_staged_refresh_keeps_indexes.py

A staged `--full-refresh` of a dlt source keeps the indexes the user made on its tables.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from tests.factories.empty_guard_runs import METHODS
from tests.factories.failure_dlt_scenarios import BEFORE, MIXED, NOW, SCHEMA, read, sync

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def _sql(project: Path, sql: str) -> list[tuple]:
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"))
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _sql_params(project: Path, sql: str, params: list) -> list[tuple]:
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"))
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def _user_indexes(project: Path) -> dict[str, str]:
    rows = _sql_params(
        project,
        "SELECT index_name, table_name FROM duckdb_indexes() WHERE schema_name = ? ORDER BY 1",
        [SCHEMA],
    )
    return dict(rows)


@pytest.mark.parametrize("method", METHODS)
def test_a_users_indexes_survive_a_staged_full_refresh(tmp_path: Path, method: str) -> None:
    assert sync(tmp_path, method, BEFORE, MIXED)["status"] == "success"
    _sql(tmp_path, f'CREATE INDEX events_v ON "{SCHEMA}".events (v)')
    _sql(tmp_path, f'CREATE INDEX dims_v ON "{SCHEMA}".dims (v)')

    result = sync(tmp_path, method, NOW, MIXED, full_refresh=True)

    assert result["status"] == "success", result.get("error")
    assert _user_indexes(tmp_path) == {"dims_v": "dims", "events_v": "events"}
    assert sorted(i for i, _v in read(tmp_path)["events"]) == [1, 2, 3, 4, 5, 6, 7, 8]


@pytest.mark.parametrize("method", METHODS)
def test_an_index_the_new_rows_break_stops_the_refresh_and_changes_nothing(
    tmp_path: Path, method: str
) -> None:
    assert sync(tmp_path, method, BEFORE, MIXED)["status"] == "success"
    before = read(tmp_path)
    _sql(tmp_path, f'CREATE UNIQUE INDEX events_u ON "{SCHEMA}".events (v)')  # still holds
    # dims ids 1, 2, 3 give 1, 2, 0; the refreshed ids 1, 2, 4 give 1, 2, 1: broken
    _sql(tmp_path, f'CREATE UNIQUE INDEX dims_mod ON "{SCHEMA}".dims ((id % 3))')

    result = sync(tmp_path, method, NOW, MIXED, full_refresh=True)

    assert result["status"] == "failed"
    assert "dims_mod" in result["error"]
    assert "DROP INDEX" in result["error"]
    assert "d4" not in result["error"] and "d2" not in result["error"]  # no row values
    assert read(tmp_path) == before
    assert set(_user_indexes(tmp_path)) == {"events_u", "dims_mod"}


@pytest.mark.parametrize("method", METHODS)
def test_a_table_with_no_index_refreshes_as_before(tmp_path: Path, method: str) -> None:
    assert sync(tmp_path, method, BEFORE, MIXED)["status"] == "success"

    result = sync(tmp_path, method, NOW, MIXED, full_refresh=True)

    assert result["status"] == "success", result.get("error")
    assert _user_indexes(tmp_path) == {}
