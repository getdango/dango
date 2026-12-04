"""tests/unit/test_db_clean_ownership_proof.py

`dango db clean` drops a table only with proof that Dango's loaders created it (real dlt, DuckDB, CLI).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest

from dango.cli.commands import mcp_debug
from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import (
    db_status,
    orphans,
    tables_by_schema,
    warehouse,
)
from tests.factories.dlt_state_projects import (
    db_clean,
    entry,
    isolate_home,
    project,
    write_sources,
)
from tests.factories.empty_guard_runs import resource, sync

pytestmark = pytest.mark.unit

DLT_TABLES = ["_dlt_loads", "_dlt_pipeline_state", "_dlt_version"]
NESTED = [{"id": 1, "kids": [{"k": 1}]}, {"id": 2, "kids": []}]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def sql(root: Path, *statements: str) -> None:
    warehouse(root).parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(warehouse(root)))
    try:
        for statement in statements:
            con.execute(statement)
    finally:
        con.close()


def source_with(name: str, *tables: tuple[str, str]) -> Any:
    """A dlt source `name` with one resource per (table, write disposition), nested rows."""

    @dlt.source(name=name)
    def _src() -> Any:
        return [
            resource(table, NESTED, mode, **({"primary_key": "id"} if mode == "merge" else {}))
            for table, mode in tables
        ]

    return _src()


def load(
    root: Path,
    name: str,
    *tables: tuple[str, str],
    dataset: str | None = None,
    full_refresh: bool = False,
) -> None:
    native = {"dataset_name": dataset} if dataset else None
    result = sync(
        DltPipelineRunner(root),
        "native",
        name,
        source_with(name, *(tables or [("events", "append")])),
        native=native,
        full_refresh=full_refresh,
    )
    assert result["status"] == "success", result


def load_then_remove(root: Path, name: str, *tables: tuple[str, str], **kwargs: Any) -> None:
    write_sources(root, entry(name))
    load(root, name, *tables, **kwargs)
    write_sources(root)


def csv_source(root: Path, name: str) -> DataSource:
    folder = root / "data" / f"{name}_files"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "a.csv").write_text("id,n\n1,x\n2,y\n", encoding="utf-8")
    config = CSVSourceConfig(directory=folder, file_pattern="*.csv")
    return DataSource(name=name, type=SourceType.CSV, csv=config)


def csv_load_then_remove(root: Path, name: str = "files") -> None:
    write_sources(root)
    (root / "data").mkdir(exist_ok=True)
    result = DltPipelineRunner(root)._run_csv_source(csv_source(root, name))
    assert result["status"] == "success", result


def cleaned(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    result = db_clean(root, monkeypatch)
    assert result.exit_code == 0, result.output
    return result.output


def raw_tables(root: Path) -> dict[str, list[str]]:
    return {s: t for s, t in tables_by_schema(root).items() if s.startswith("raw")}


# --- real orphans keep being cleaned -------------------------------------------------------------


def test_removed_sources_loaded_by_dlt_are_still_dropped_completely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: merge (with its staging schema), replace, child tables, a custom `raw_x` dataset."""
    root = project(tmp_path, "p1")
    load_then_remove(root, "mrg", ("orders", "merge"), ("People Data", "replace"))
    load_then_remove(root, "rep", ("events", "replace"))
    load_then_remove(root, "cust", dataset="raw_x")
    load_then_remove(root, "norm", dataset="Raw-Dash")
    assert {"raw_mrg", "raw_mrg_staging", "raw_rep", "raw_x", "raw_dash"} <= set(raw_tables(root))
    assert "orders__kids" in raw_tables(root)["raw_mrg"]

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {}
    assert "Kept" not in output
    # dlt's tables hold the proof, so they go last
    assert output.index("Dropped raw_x.events") < output.index("Dropped raw_mrg._dlt_version")


def test_a_table_only_an_older_schema_version_lists_is_still_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replace source that lost `b`, then `--full-refresh`: the latest version no longer lists it."""
    root = project(tmp_path, "p1", entry("shr"))
    load(root, "shr", ("a", "replace"), ("b", "replace"))
    load(root, "shr", ("a", "replace"), full_refresh=True)
    write_sources(root)
    assert "b" in raw_tables(root)["raw_shr"]

    cleaned(root, monkeypatch)

    assert raw_tables(root) == {}


def test_a_removed_file_source_is_still_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: `raw_<n>.<n>` with file metadata for `<n>`."""
    root = project(tmp_path, "p1")
    csv_load_then_remove(root)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {}
    assert "Dropped raw_files.files" in output


# --- tables without proof are kept ---------------------------------------------------------------


def test_the_users_own_schema_and_raw_table_are_kept_without_a_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    sql(
        root,
        "CREATE SCHEMA raw_mine",
        "CREATE TABLE raw_mine.t AS SELECT 1 AS id",
        "CREATE SCHEMA raw",
        "CREATE TABLE raw.loose AS SELECT 1 AS id",
    )

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw": ["loose"], "raw_mine": ["t"]}
    for name in ('"raw_mine"."t"', '"raw"."loose"'):
        assert f"DROP TABLE {name}" in output
    assert "Kept raw_mine.t: Dango has no record that it created it" in output
    assert "No orphaned tables found" in output
    assert "Dropped" not in output


def test_a_hand_made_table_in_a_dlt_schema_is_kept_with_the_dlt_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(root, "CREATE TABLE raw_ev.my_own AS SELECT 1 AS id")

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_ev": [*DLT_TABLES, "my_own"]}
    assert "Dropped raw_ev.events" in output
    assert "Dropped raw_ev._dlt" not in output
    assert "Kept raw_ev.my_own: Dango has no record that it created it" in output
    assert "stay while other tables in raw_ev are kept" in output
    assert "--full-refresh" in output

    sql(root, "DROP TABLE raw_ev.my_own")
    cleaned(root, monkeypatch)

    assert raw_tables(root) == {}


def test_the_advice_for_a_source_added_again_works_and_leaves_the_kept_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(root, "CREATE TABLE raw_ev.my_own AS SELECT 1 AS id")
    cleaned(root, monkeypatch)
    write_sources(root, entry("ev"))

    load(root, "ev", full_refresh=True)

    assert {"events", "my_own"} <= set(raw_tables(root)["raw_ev"])


def test_a_view_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(root, "CREATE VIEW raw_ev.my_view AS SELECT 1 AS id")

    output = cleaned(root, monkeypatch)

    assert raw_tables(root)["raw_ev"] == [*DLT_TABLES, "my_view"]
    assert 'DROP VIEW "raw_ev"."my_view"' in output
    assert "Failed to drop" not in output


def test_a_view_that_took_a_recorded_name_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(root, "DROP TABLE raw_ev.events", "CREATE VIEW raw_ev.events AS SELECT 1 AS id")

    output = cleaned(root, monkeypatch)

    assert raw_tables(root)["raw_ev"] == [*DLT_TABLES, "events"]
    assert 'DROP VIEW "raw_ev"."events"' in output


def test_a_record_proves_only_tables_of_its_own_schema_spelled_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(
        root,
        "CREATE SCHEMA raw_other",
        "CREATE TABLE raw_other.events AS SELECT 1 AS id",
        "DROP TABLE raw_ev.events",
        'CREATE TABLE raw_ev."Events" AS SELECT 1 AS id',
    )

    cleaned(root, monkeypatch)

    assert raw_tables(root)["raw_other"] == ["events"]
    assert "Events" in raw_tables(root)["raw_ev"]


def test_a_hand_made_table_in_a_staging_schema_keeps_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "mrg", ("orders", "merge"))
    sql(root, "CREATE TABLE raw_mrg_staging.my_own AS SELECT 1 AS id")

    cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_mrg_staging": ["_dlt_version", "my_own"]}


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE raw_ev._dlt_version SET schema = 'not json'",
        "UPDATE raw_ev._dlt_version SET schema = '[1, 2]'",
        'UPDATE raw_ev._dlt_version SET schema = \'{"tables": ["events"]}\'',
        "UPDATE raw_ev._dlt_version SET schema = ''",
        "ALTER TABLE raw_ev._dlt_version DROP COLUMN schema",
        "DROP TABLE raw_ev._dlt_version",
    ],
    ids=["not-json", "not-an-object", "tables-not-a-map", "empty", "no-column", "no-table"],
)
def test_an_unreadable_dlt_record_keeps_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(root, damage)
    before = raw_tables(root)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == before
    assert "Dropped" not in output


def test_one_unreadable_version_row_keeps_the_whole_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(
        root,
        "INSERT INTO raw_ev._dlt_version SELECT * REPLACE ('{' AS schema) "
        "FROM raw_ev._dlt_version LIMIT 1",
    )
    before = raw_tables(root)

    cleaned(root, monkeypatch)

    assert raw_tables(root) == before


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM _dango_file_metadata",
        "UPDATE _dango_file_metadata SET source_name = 'other'",
        "ALTER TABLE _dango_file_metadata RENAME COLUMN source_name TO renamed",
        "DROP TABLE _dango_file_metadata",
    ],
    ids=["no-rows", "another-source", "unreadable", "no-table"],
)
def test_a_file_table_without_its_metadata_rows_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    root = project(tmp_path, "p1")
    csv_load_then_remove(root)
    sql(root, damage)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_files": ["files"]}
    assert "Kept raw_files.files: Dango has no record that it created it" in output


def test_file_metadata_proves_only_the_table_named_after_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    csv_load_then_remove(root)
    sql(
        root,
        "CREATE TABLE raw_files.my_own AS SELECT 1 AS id",
        "CREATE SCHEMA raw_copy",
        "CREATE TABLE raw_copy.files AS SELECT 1 AS id",
    )

    cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_copy": ["files"], "raw_files": ["my_own"]}


# --- real Dango leftovers that have no proof are kept --------------------------------------------


def test_a_first_ever_full_refresh_leaves_no_record_so_its_tables_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "first", ("orders", "merge"), full_refresh=True)
    before = raw_tables(root)
    assert before == {"raw_first": ["orders", "orders__kids"]}

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == before
    assert "Kept raw_first.orders__kids" in output


def test_a_backup_left_by_a_killed_file_refresh_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    csv_load_then_remove(root)
    with (
        patch.object(CSVLoader, "load", side_effect=SystemExit(1)),
        patch("dango.ingestion.dlt_runner.finish_aborted_refresh", return_value=None),
        pytest.raises(SystemExit),
    ):
        DltPipelineRunner(root)._run_csv_source(csv_source(root, "files"), full_refresh=True)
    assert raw_tables(root) == {"raw_files": ["files_pre_refresh_backup"]}

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_files": ["files_pre_refresh_backup"]}
    assert "Kept raw_files.files_pre_refresh_backup" in output


# --- every report agrees with db clean -----------------------------------------------------------


def _mcp_orphans(root: Path, monkeypatch: pytest.MonkeyPatch) -> set[tuple[str, str]]:
    monkeypatch.setattr(mcp_debug, "_get_project_root", lambda: root)
    report = mcp_debug.get_warehouse_health()
    return {(item["schema"], item["table"]) for item in report["orphaned_tables"]}


@pytest.mark.parametrize("report", [lambda r, m: set(orphans(r)), _mcp_orphans], ids=["web", "mcp"])
def test_the_orphan_reports_list_only_what_db_clean_drops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: Callable[..., set[tuple[str, str]]]
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(root, "CREATE TABLE raw_ev.my_own AS SELECT 1 AS id")

    assert report(root, monkeypatch) == {("raw_ev", "events"), ("raw_ev", "events__kids")}


def test_status_reports_a_kept_table_as_kept_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(root, "CREATE TABLE raw_ev.my_own AS SELECT 1 AS id")

    result = db_status(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "Kept raw_ev.my_own" in result.output
    assert "Configured Tables" not in result.output
    listed = result.output.split("Orphaned Tables", 1)[1]
    assert "events" in listed
    assert "my_own" not in listed
    assert "_dlt_" not in listed
