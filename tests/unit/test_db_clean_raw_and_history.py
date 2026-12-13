"""tests/unit/test_db_clean_raw_and_history.py

`db clean` keeps file load history and never leaves a source unable to sync (real dlt, DuckDB, CLI).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import dlt
import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import db_status, ids_in, plant, warehouse
from tests.factories.dlt_state_projects import (
    db_clean,
    entry,
    isolate_home,
    named_source,
    pipeline_dirs,
    project,
    write_sources,
)
from tests.factories.empty_guard_runs import resource, sync
from tests.factories.ownership_runs import cleaned, load_then_remove, raw_tables, sql

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


# --- file load history ---------------------------------------------------------------------------


def csv_entry(root: Path, name: str) -> dict[str, Any]:
    folder = root / "data" / f"{name}_files"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "a.csv").write_text("id,n\n1,x\n2,y\n", encoding="utf-8")
    return {
        "name": name,
        "type": "csv",
        "csv": {"directory": str(folder), "file_pattern": "*.csv"},
    }


def csv_sync(root: Path, config: dict[str, Any]) -> None:
    source = DataSource(
        name=config["name"], type=SourceType.CSV, csv=CSVSourceConfig(**config["csv"])
    )
    result = DltPipelineRunner(root)._run_csv_source(source)
    assert result["status"] == "success", result


def history(root: Path) -> dict[str, int]:
    """File metadata rows per source name."""
    con = duckdb.connect(str(warehouse(root)), read_only=True)
    try:
        rows = con.execute(
            "SELECT source_name, COUNT(*) FROM _dango_file_metadata GROUP BY source_name"
        ).fetchall()
    finally:
        con.close()
    return dict(rows)


def plant_history(root: Path, *names: str) -> None:
    sql(root, "CREATE TABLE IF NOT EXISTS _dango_file_metadata (source_name VARCHAR)")
    for name in names:
        sql(root, f"INSERT INTO _dango_file_metadata VALUES ('{name}')")


def test_a_table_in_raw_named_like_a_file_source_leaves_that_sources_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    files = csv_entry(root, "events")
    write_sources(root, files, entry("b", dataset_name="raw"))
    csv_sync(root, files)
    result = sync(
        DltPipelineRunner(root), "native", "b", named_source("b", 3), native={"dataset_name": "raw"}
    )
    assert result["status"] == "success", result
    write_sources(root, files)

    cleaned(root, monkeypatch)

    assert history(root) == {"events": 1}
    csv_sync(root, files)
    assert ids_in(root, "raw_events") == [1, 2]


@pytest.mark.parametrize(
    "leftover,enabled",
    [("a", True), ("A", True), ("a", False)],
    ids=["enabled", "another-letter-case", "disabled"],
)
def test_history_of_a_configured_source_is_never_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leftover: str, enabled: bool
) -> None:
    """`raw_a.a` is a leftover (`a` now loads elsewhere), but `a` is still configured.

    Source names load in lower case; older loads can have recorded another spelling.
    """
    root = project(tmp_path, "p1", entry("a", dataset_name="raw_new") | {"enabled": enabled})
    plant(root, f"raw_{leftover}", [leftover], proven=True)
    plant_history(root, leftover)

    cleaned(root, monkeypatch)

    assert raw_tables(root) == {}
    assert history(root) == {leftover: 1}


def test_history_stays_when_the_sources_own_file_table_was_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    plant(root, "raw_files", ["other"], proven=True)
    plant(root, "raw_elsewhere", ["files"], proven=True)  # same table name, not its file table
    plant_history(root, "files")

    output = cleaned(root, monkeypatch)

    assert "Dropped raw_files.other" in output
    assert "Dropped raw_elsewhere.files" in output
    assert history(root) == {"files": 1}


def test_history_goes_with_the_file_table_of_a_removed_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control."""
    root = project(tmp_path, "p1")
    files = csv_entry(root, "files")
    csv_sync(root, files)
    write_sources(root)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == {}
    assert history(root) == {}
    assert "Cleaned metadata for 'files' (1 entries)" in output


# --- the `raw` dataset ---------------------------------------------------------------------------


def raw_source(disposition: str, rows: int) -> Any:
    """Source `b` with `events` ids 1..rows; `append` is incremental, so ids never repeat."""
    if disposition == "append":
        return named_source("b", rows)

    @dlt.source(name="b")
    def _src() -> Any:
        data = [{"id": i} for i in range(1, rows + 1)]
        return resource("events", data, disposition, primary_key="id")

    return _src()


def raw_sync(root: Path, disposition: str, rows: int) -> list[int] | str:
    """One normal sync of `b` into the dataset `raw`; the ids then in `raw.events`."""
    result = sync(
        DltPipelineRunner(root),
        "native",
        "b",
        raw_source(disposition, rows),
        native={"dataset_name": "raw"},
    )
    assert result["status"] == "success", result
    return ids_in(root, "raw")


def removed_raw_source(root: Path, disposition: str = "append") -> None:
    write_sources(root, entry("b", dataset_name="raw"))
    raw_sync(root, disposition, 3)
    raw_sync(root, disposition, 4)
    write_sources(root)


def added_again(root: Path, disposition: str = "append") -> None:
    write_sources(root, entry("b", dataset_name="raw"))
    assert raw_sync(root, disposition, 6) == list(range(1, 7))
    assert raw_sync(root, disposition, 7) == list(range(1, 8))


@pytest.mark.parametrize("disposition", ["append", "merge"])
def test_a_removed_raw_dataset_source_can_be_added_back_after_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disposition: str
) -> None:
    root = project(tmp_path, "p1")
    removed_raw_source(root, disposition)
    before = raw_tables(root)["raw"]

    output = cleaned(root, monkeypatch)

    assert raw_tables(root)["raw"] == before
    assert pipeline_dirs(root) == ["b"]  # the data stays, so its cursor stays
    assert "Dropped raw." not in output
    assert "a later 'dango db clean'" not in output
    assert "Kept raw.events: dlt's record in raw stays" in output
    assert "so 'dango db clean' does not remove it." in output
    added_again(root, disposition)


def test_removing_the_users_table_from_raw_promises_and_drops_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_raw_source(root)
    sql(root, "CREATE TABLE raw.loose AS SELECT 1 AS id")

    output = cleaned(root, monkeypatch)

    assert "Kept raw.loose: Dango has no record that it created it" in output
    assert "until raw.loose" not in output
    assert "a later 'dango db clean'" not in output
    sql(root, "DROP TABLE raw.loose")
    assert "Dropped" not in cleaned(root, monkeypatch)
    added_again(root)


def test_status_says_a_raw_table_with_a_record_will_not_be_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_raw_source(root)

    result = db_status(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "so 'dango db clean' does not remove it." in result.output
    assert "Orphaned Tables" not in result.output


def test_a_kept_line_does_not_assume_a_sql_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    sql(root, "CREATE SCHEMA raw_mine", "CREATE TABLE raw_mine.t AS SELECT 1 AS id")

    output = cleaned(root, monkeypatch)

    assert "'dango db clean' leaves it" in output
    assert "the duckdb Python package installed with Dango" in output
    assert 'DROP TABLE "raw_mine"."t"' in output


def test_a_single_held_table_is_called_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = project(tmp_path, "p1")
    plant(root, "raw_x", ["_dlt_version"])
    sql(
        root,
        "DROP TABLE raw_x._dlt_version",
        'CREATE TABLE raw_x._dlt_version AS SELECT \'{"tables": {"_dlt_version": {}}}\' AS schema',
        "CREATE TABLE raw_x.my_own AS SELECT 1 AS id",
    )

    output = cleaned(root, monkeypatch)

    assert "so it stays until raw_x.my_own is removed" in output
    assert "a later 'dango db clean' then removes it." in output


def test_a_record_that_cannot_prove_itself_is_not_given_an_end_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(
        root,
        "UPDATE raw_ev._dlt_version SET schema = "
        "json_object('tables', json_object('events', json_extract(schema, '$.tables.events')))",
    )

    output = cleaned(root, monkeypatch)

    assert "Kept raw_ev.events: " in output
    assert "cannot show later that it created it, so 'dango db clean' leaves it." in output
    assert "until" not in output


# --- partial and interrupted cleans --------------------------------------------------------------


class _FailingDrop:
    """A write connection whose DROP of `target` raises `error`; everything else is real."""

    def __init__(self, conn: Any, target: str, error: BaseException) -> None:
        self._conn, self._target, self._error = conn, target, error

    def execute(self, query: str, *args: Any) -> Any:
        if query.startswith("DROP TABLE") and self._target in query:
            raise self._error
        return self._conn.execute(query, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def clean_failing_at(
    root: Path, monkeypatch: pytest.MonkeyPatch, target: str, error: BaseException
) -> Any:
    real = duckdb.connect
    opened: list[Any] = []

    def connect(path: Any, *args: Any, **kwargs: Any) -> Any:
        conn = real(path, *args, **kwargs)
        if args or kwargs:  # a read-only connection
            return conn
        opened.append(conn)
        return _FailingDrop(conn, target, error)

    with monkeypatch.context() as patched:
        patched.setattr(duckdb, "connect", connect)
        result = db_clean(root, patched)
    for conn in opened:
        conn.close()  # what the end of the process does: an open transaction is discarded
    return result


def removed_default_source(root: Path) -> None:
    """`b` synced twice and removed, loading into `raw_b`."""
    write_sources(root, entry("b"))
    for rows in (3, 4):
        result = sync(DltPipelineRunner(root), "native", "b", named_source("b", rows))
        assert result["status"] == "success", result
    write_sources(root)


def default_added_again(root: Path) -> None:
    write_sources(root, entry("b"))
    result = sync(DltPipelineRunner(root), "native", "b", named_source("b", 6))
    assert result["status"] == "success", result
    assert ids_in(root, "raw_b") == list(range(1, 7))


@pytest.mark.parametrize(
    "error", [KeyboardInterrupt(), duckdb.InterruptException("INTERRUPT")], ids=["python", "duckdb"]
)
@pytest.mark.parametrize("target", ['"events"', '"_dlt_loads"', '"_dlt_version"'])
def test_an_interrupted_clean_drops_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, error: BaseException
) -> None:
    root = project(tmp_path, "p1")
    removed_default_source(root)
    before = raw_tables(root)

    result = clean_failing_at(root, monkeypatch, target, error)

    assert result.exit_code == 1, result.output
    assert "Dropped" not in result.output
    assert "Removed" not in result.output
    assert raw_tables(root) == before
    assert pipeline_dirs(root) == ["b"]
    default_added_again(root)


def test_an_interrupted_clean_keeps_file_tables_and_their_history_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    first, second = csv_entry(root, "one"), csv_entry(root, "two")
    csv_sync(root, first)
    csv_sync(root, second)
    write_sources(root)

    clean_failing_at(root, monkeypatch, '"raw_two"', KeyboardInterrupt())

    assert raw_tables(root) == {"raw_one": ["one"], "raw_two": ["two"]}
    assert history(root) == {"one": 1, "two": 1}


def test_a_failed_drop_keeps_its_whole_schema_and_the_rest_is_still_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    removed_default_source(root)
    files = csv_entry(root, "files")
    csv_sync(root, files)
    write_sources(root)
    before = raw_tables(root)["raw_b"]

    result = clean_failing_at(root, monkeypatch, '"_dlt_loads"', duckdb.Error("refused"))

    assert result.exit_code == 0, result.output
    assert raw_tables(root) == {"raw_b": before}
    assert "Failed to drop raw_b._dlt_loads: refused" in result.output
    assert "Nothing in raw_b was dropped." in result.output
    assert "Dropped raw_b." not in result.output
    assert "Dropped raw_files.files" in result.output
    assert history(root) == {}
    assert "Removed 1/5 orphaned table(s)" in result.output
    assert pipeline_dirs(root) == ["b"]
    default_added_again(root)


# --- the record is read fail-closed --------------------------------------------------------------


def test_a_row_whose_tables_are_not_a_map_beside_good_rows_keeps_the_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1")
    load_then_remove(root, "ev")
    sql(
        root,
        "INSERT INTO raw_ev._dlt_version SELECT * REPLACE ('{\"tables\": []}' AS schema) "
        "FROM raw_ev._dlt_version LIMIT 1",
    )
    before = raw_tables(root)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == before
    assert "Dropped" not in output
