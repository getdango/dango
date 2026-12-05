"""tests/unit/test_db_clean_reused_names.py

A recorded name is not enough: `db clean` keeps a table that does not look like the loader's own.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import db_status, orphans
from tests.factories.dlt_state_projects import entry, isolate_home, project, write_sources
from tests.factories.empty_guard_runs import resource, sync
from tests.factories.ownership_runs import (
    DLT_TABLES,
    cleaned,
    load,
    load_then_remove,
    raw_tables,
    sql,
)

pytestmark = pytest.mark.unit

EV_TABLES = [*DLT_TABLES, "events", "events__kids"]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def one_line(output: str) -> str:
    """The output with the console's line wrapping undone."""
    return " ".join(output.split())


def replaced_by(root: Path, table: str, query: str) -> None:
    """The user replaces `table` with a table of their own, built by `query`."""
    sql(
        root,
        f"CREATE TABLE main.mine AS {query}",
        f"DROP TABLE {table}",
        f"CREATE TABLE {table} AS SELECT * FROM main.mine",
        "DROP TABLE main.mine",
    )


def csv_load_then_remove(root: Path) -> None:
    write_sources(root)
    folder = root / "data" / "files_in"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "a.csv").write_text("id,n\n1,x\n2,y\n", encoding="utf-8")
    config = CSVSourceConfig(directory=folder, file_pattern="*.csv")
    source = DataSource(name="files", type=SourceType.CSV, csv=config)
    result = DltPipelineRunner(root)._run_csv_source(source)
    assert result["status"] == "success", result


# --- the user's own table under a recorded name --------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1 AS id, 'mine' AS note",
        "SELECT 1 AS id",  # nothing but a column dlt also had
        "SELECT 1 AS id WHERE false",  # empty
        "SELECT *, 1 AS my_total FROM raw_ev.events",  # derived from the loaded rows
        "SELECT * EXCLUDE (_dlt_id) FROM raw_ev.events",
        "SELECT * EXCLUDE (_dlt_load_id) FROM raw_ev.events",
        "SELECT * FROM raw_ev.events__kids",  # dlt columns, but another table's
    ],
    ids=[
        "own-columns",
        "shared-column",
        "empty",
        "extra-column",
        "no-row-id",
        "no-load-id",
        "other",
    ],
)
def test_the_users_table_under_a_recorded_name_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    replaced_by(root, "raw_ev.events", query)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_ev": EV_TABLES}
    assert "Dropped" not in output
    assert "Kept raw_ev.events: a load once recorded this name" in one_line(output)
    assert 'DROP TABLE "raw_ev"."events"' in one_line(output)

    sql(root, "DROP TABLE raw_ev.events")  # the user's own way out
    cleaned(root, monkeypatch)

    assert raw_tables(root) == {}


@pytest.mark.parametrize("table", ["events__kids", "m"])
def test_the_same_holds_for_a_child_table_and_a_merge_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev", ("events", "append"), ("m", "merge"))
    replaced_by(root, f"raw_ev.{table}", "SELECT 1 AS id")
    before = raw_tables(root)["raw_ev"]

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_ev": before}
    assert f'DROP TABLE "raw_ev"."{table}"' in one_line(output)


@pytest.mark.parametrize("missing", ["_dlt_id", "_dlt_parent_id", "_dlt_list_idx"])
def test_a_nested_table_missing_one_of_dlts_columns_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    replaced_by(
        root, "raw_ev.events__kids", f"SELECT * EXCLUDE ({missing}) FROM raw_ev.events__kids"
    )

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_ev": EV_TABLES}
    assert 'DROP TABLE "raw_ev"."events__kids"' in one_line(output)


def test_the_users_table_in_a_merge_staging_schema_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "mrg", ("orders", "merge"))
    replaced_by(root, "raw_mrg_staging.orders", "SELECT 1 AS id")

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_mrg_staging": ["_dlt_version", "orders", "orders__kids"]}
    assert 'DROP TABLE "raw_mrg_staging"."orders"' in one_line(output)


def test_status_and_the_orphan_report_keep_it_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    replaced_by(root, "raw_ev.events", "SELECT 1 AS id")

    result = db_status(root, monkeypatch)

    assert orphans(root) == []
    assert result.exit_code == 0, result.output
    assert "Kept raw_ev.events: " in result.output
    assert "Orphaned Tables" not in result.output


# --- file sources --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1 AS id, 'mine' AS note",
        "SELECT * EXCLUDE (_dango_filename) FROM raw_files.files",
        "SELECT * EXCLUDE (_dango_file_mtime) FROM raw_files.files",
        "SELECT * EXCLUDE (_dango_loaded_at) FROM raw_files.files",
        "SELECT * EXCLUDE (_dango_deleted) FROM raw_files.files",
    ],
    ids=["own-columns", "no-filename", "no-mtime", "no-loaded-at", "no-deleted"],
)
def test_the_users_table_in_place_of_a_file_table_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    root = project(tmp_path, "p1")
    csv_load_then_remove(root)
    replaced_by(root, "raw_files.files", query)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_files": ["files"]}
    assert "Kept raw_files.files: " in output
    assert 'DROP TABLE "raw_files"."files"' in one_line(output)


# --- the loader's own tables are still cleaned (controls) ----------------------------------------


def test_tables_after_a_full_refresh_are_still_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dango's full-refresh swap copies the tables, which drops their NOT NULL constraints."""
    root = project(tmp_path, "p1", entry("ev"))
    load(root, "ev", ("events", "append"), ("m", "merge"))
    load(root, "ev", ("events", "append"), ("m", "merge"), full_refresh=True)
    write_sources(root)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {}
    assert "Kept" not in output


def test_evolved_and_emptied_tables_are_still_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1", entry("ev"))
    runner = DltPipelineRunner(root)
    for rows, disposition in (
        ([{"id": 1}], "append"),
        ([{"id": "two", "Later Col": 2, "nested": {"a": 1}}], "append"),
    ):
        source = _one_resource_source("ev", "events", rows, disposition)
        assert sync(runner, "native", "ev", source)["status"] == "success"
    for rows in ([{"id": 1}], []):
        source = _one_resource_source("ev", "gone", rows, "replace")
        result = sync(runner, "native", "ev", source, allow_empty_replace=True)
        assert result["status"] == "success", result
    write_sources(root)
    assert {"events", "gone"} <= set(raw_tables(root)["raw_ev"])

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {}
    assert "Kept" not in output


def _one_resource_source(name: str, table: str, rows: list[Any], disposition: str) -> Any:
    import dlt

    @dlt.source(name=name)
    def _src() -> Any:
        return resource(table, rows, disposition)

    return _src()


def test_a_column_any_stored_version_recorded_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later version that records fewer columns takes nothing away."""
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(
        root,
        "INSERT INTO raw_ev._dlt_version SELECT * REPLACE "
        '(\'{"tables": {"events": {"columns": {}}}}\' AS schema) FROM raw_ev._dlt_version LIMIT 1',
    )

    cleaned(root, monkeypatch)

    assert raw_tables(root) == {}


def test_a_table_without_dlt_columns_is_kept_with_its_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shape dlt gives Arrow and pandas data: recorded, but no `_dlt_load_id` / `_dlt_id`."""
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(
        root,
        "ALTER TABLE raw_ev.events DROP COLUMN _dlt_load_id",
        "ALTER TABLE raw_ev.events DROP COLUMN _dlt_id",
    )

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_ev": EV_TABLES}
    assert "Dropped" not in output


def test_a_column_only_a_full_refresh_brought_keeps_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The full-refresh swap does not record its columns, so nothing shows the load made this one."""
    root = project(tmp_path, "p1", entry("ev"))
    runner = DltPipelineRunner(root)
    for rows, full_refresh in (([{"id": 1}], False), ([{"id": 1, "added": 2}], True)):
        source = _one_resource_source("ev", "events", rows, "append")
        result = sync(runner, "native", "ev", source, full_refresh=full_refresh)
        assert result["status"] == "success", result
    write_sources(root)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {"raw_ev": [*DLT_TABLES, "events"]}
    assert "Kept raw_ev.events: " in output
