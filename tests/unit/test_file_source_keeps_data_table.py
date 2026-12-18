"""tests/unit/test_file_source_keeps_data_table.py

A `csv` / `local_files` sync leaves a table or view named `data` in its schema alone. Real DuckDB.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from tests.factories.custom_dataset_projects import ids_in, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import entry_of, source_of
from tests.factories.shared_dataset_runs import (
    FILE_KINDS,
    file_entry_of,
    file_source,
    sync_tables,
    write_ids,
)

pytestmark = pytest.mark.unit

FILES = [100, 101]
THEIRS = [7, 8, 9]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def ok(summary: dict[str, Any]) -> None:
    assert summary["failed_count"] == 0, summary["failed_sources"]


def set_up(tmp_path: Path, kind: str) -> Path:
    root = project(tmp_path, "p", file_entry_of(kind, "f"))
    write_ids(root, "f", FILES)
    return root


def sql(root: Path, *statements: str) -> None:
    (root / "data").mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    try:
        for statement in statements:
            con.execute(statement)
    finally:
        con.close()


def hand_make_data_table(root: Path) -> None:
    values = ", ".join(f"({i})" for i in THEIRS)
    sql(
        root,
        "CREATE SCHEMA IF NOT EXISTS raw_f",
        "CREATE TABLE raw_f.data (id BIGINT)",
        f"INSERT INTO raw_f.data VALUES {values}",
    )


@pytest.mark.parametrize("kind", FILE_KINDS)
class TestATableNamedDataBesideAFileSource:
    def test_it_survives_the_first_sync_and_later_syncs(self, tmp_path: Path, kind: str) -> None:
        root = set_up(tmp_path, kind)
        hand_make_data_table(root)

        ok(sync_tables(root, [file_source(kind, "f")], {}))
        assert ids_in(root, "raw_f", "data") == THEIRS
        ok(sync_tables(root, [file_source(kind, "f")], {}))

        assert ids_in(root, "raw_f", "data") == THEIRS
        assert ids_in(root, "raw_f", "f") == FILES

    @pytest.mark.parametrize("allow_empty_replace", [False, True])
    def test_it_survives_a_full_refresh(
        self, tmp_path: Path, kind: str, allow_empty_replace: bool
    ) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [file_source(kind, "f")], {}))
        hand_make_data_table(root)
        write_ids(root, "f", [200])

        ok(
            sync_tables(
                root,
                [file_source(kind, "f")],
                {},
                full_refresh=True,
                allow_empty_replace=allow_empty_replace,
            )
        )

        assert ids_in(root, "raw_f", "data") == THEIRS
        assert ids_in(root, "raw_f", "f") == [200]

    def test_another_sources_table_in_a_shared_dataset_survives(
        self, tmp_path: Path, kind: str
    ) -> None:
        root = project(tmp_path, "p", file_entry_of(kind, "f"), entry_of("native", "a", "raw_f"))
        write_ids(root, "f", FILES)
        ok(sync_tables(root, [source_of("native", "a", "raw_f")], {"a": {"data": THEIRS}}))

        ok(sync_tables(root, [file_source(kind, "f")], {}))

        assert ids_in(root, "raw_f", "data") == THEIRS
        assert ids_in(root, "raw_f", "f") == FILES

    def test_a_view_named_data_survives_and_does_not_fail_the_sync(
        self, tmp_path: Path, kind: str
    ) -> None:
        root = set_up(tmp_path, kind)
        sql(root, "CREATE SCHEMA raw_f", "CREATE VIEW raw_f.data AS SELECT 7 AS id")

        ok(sync_tables(root, [file_source(kind, "f")], {}))

        assert ids_in(root, "raw_f", "data") == [7]
        assert tables_by_schema(root)["raw_f"] == ["data", "f"]


@pytest.mark.parametrize("kind", FILE_KINDS)
def test_a_source_named_data_still_loads_into_its_own_table(tmp_path: Path, kind: str) -> None:
    root = project(tmp_path, "p", file_entry_of(kind, "data"))
    write_ids(root, "data", FILES)

    ok(sync_tables(root, [file_source(kind, "data")], {}))
    write_ids(root, "data", [200])
    ok(sync_tables(root, [file_source(kind, "data")], {}, full_refresh=True))

    assert ids_in(root, "raw_data", "data") == [200]
