"""tests/unit/test_file_source_foreign_table.py

A csv / local_files sync never replaces or writes into a table the file loader did not make
(real DuckDB). The loader's table always has ``_dango_filename``; a user's own table named like
the source, or a table another kind of source left there, does not.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.partial_file_source import NAME, SCHEMA, make_source, run_method, write_good

pytestmark = pytest.mark.unit

LIVE = f"{SCHEMA}.{NAME}"


@pytest.fixture(params=["csv", "local_files"])
def kind(request) -> str:
    return request.param


@pytest.fixture
def uploads(tmp_path: Path) -> Path:
    directory = tmp_path / "uploads"
    directory.mkdir()
    write_good(directory / "a.csv", ["1,a", "2,a"])
    return directory


@pytest.fixture
def runner(tmp_path: Path) -> DltPipelineRunner:
    runner = DltPipelineRunner(tmp_path)
    runner.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
    return runner


def _sql(runner: DltPipelineRunner, *statements: str) -> list[tuple]:
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        rows: list[tuple] = []
        for statement in statements:
            rows = conn.execute(statement).fetchall()
        return rows
    finally:
        conn.close()


def _own_table(runner: DltPipelineRunner, columns: str = "id INTEGER, note VARCHAR") -> None:
    _sql(
        runner,
        f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}",
        f"CREATE TABLE {LIVE} ({columns})",
        f"INSERT INTO {LIVE} VALUES (999, 'mine')",
    )


def _tables(runner: DltPipelineRunner) -> list[str]:
    rows = _sql(
        runner,
        "SELECT table_name FROM information_schema.tables "
        f"WHERE lower(table_schema) = '{SCHEMA}' ORDER BY 1",
    )
    return [r[0] for r in rows]


def _records(runner: DltPipelineRunner) -> list[tuple]:
    if "_dango_file_metadata" not in {
        r[0] for r in _sql(runner, "SELECT table_name FROM information_schema.tables")
    }:
        return []
    return _sql(runner, "SELECT source_name, status FROM _dango_file_metadata")


def _assert_untouched(runner: DltPipelineRunner, result: dict, columns: list[str]) -> None:
    assert result["status"] in ("failed", "error")
    assert result["rows_loaded"] == 0
    assert LIVE in result["error"]
    assert "_dango_filename" in result["error"]
    assert _sql(runner, f"SELECT * FROM {LIVE}") == [(999, "mine")]
    assert [r[0] for r in _sql(runner, f"DESCRIBE {LIVE}")] == columns
    assert _tables(runner) == [NAME]  # no build table left beside it
    assert _records(runner) == []


@pytest.mark.parametrize(
    "columns", ["id INTEGER, note VARCHAR", "id INTEGER, item VARCHAR"], ids=["other", "same"]
)
def test_full_refresh_does_not_replace_a_table_the_loader_did_not_make(
    kind, uploads, runner, columns
):
    _own_table(runner, columns)
    result = run_method(runner, make_source(kind, uploads), full_refresh=True)
    _assert_untouched(runner, result, [c.split()[0] for c in columns.split(", ")])


def test_full_refresh_does_not_replace_an_empty_table_the_loader_did_not_make(
    kind, uploads, runner
):
    _own_table(runner)
    _sql(runner, f"DELETE FROM {LIVE}")
    result = run_method(runner, make_source(kind, uploads), full_refresh=True)
    assert result["status"] == "failed"
    assert [r[0] for r in _sql(runner, f"DESCRIBE {LIVE}")] == ["id", "note"]
    assert _tables(runner) == [NAME]


def test_a_loader_table_whose_file_name_column_was_dropped_is_not_replaced(kind, uploads, runner):
    """Changed in 1.0.15: it was rebuilt from the files; it cannot be told from a user's table."""
    src = make_source(kind, uploads)
    assert run_method(runner, src)["status"] == "success"
    _sql(runner, f"ALTER TABLE {LIVE} DROP COLUMN _dango_filename")
    before = _sql(runner, f"SELECT * FROM {LIVE}")

    for full_refresh in (True, False):
        result = run_method(runner, src, full_refresh=full_refresh)
        assert result["status"] in ("failed", "error")
        assert "_dango_filename" in result["error"]
        assert _sql(runner, f"SELECT * FROM {LIVE}") == before
        assert _tables(runner) == [NAME]


def test_a_full_refresh_is_refused_before_any_file_is_read(kind, uploads, runner, monkeypatch):
    """The refusal comes before the build: not only at the swap, after every file has loaded."""
    _own_table(runner)
    loads: list[str] = []
    real_load = CSVLoader.load

    def counted_load(self, *args, **kwargs):
        loads.append("load")
        return real_load(self, *args, **kwargs)

    monkeypatch.setattr(CSVLoader, "load", counted_load)
    result = run_method(runner, make_source(kind, uploads), full_refresh=True)
    _assert_untouched(runner, result, ["id", "note"])
    assert loads == []
    assert not (runner.project_root / ".dango" / "state" / "refresh_builds").exists() or not any(
        (runner.project_root / ".dango" / "state" / "refresh_builds").iterdir()
    )


def test_plain_sync_does_not_write_into_a_table_the_loader_did_not_make(kind, uploads, runner):
    # same columns as the files: the schema check alone let the rows in
    _own_table(runner, "id INTEGER, item VARCHAR")
    result = run_method(runner, make_source(kind, uploads))
    _assert_untouched(runner, result, ["id", "item"])


def test_a_table_made_during_the_load_is_not_replaced_at_the_swap(
    kind, uploads, runner, monkeypatch
):
    # The swap transaction checks again: the table can appear while the files load
    real_load = CSVLoader.load

    def load_then_make_table(self, *args, **kwargs):
        result = real_load(self, *args, **kwargs)
        _own_table(runner)
        return result

    monkeypatch.setattr(CSVLoader, "load", load_then_make_table)
    result = run_method(runner, make_source(kind, uploads), full_refresh=True)
    assert result["status"] == "failed"
    assert "_dango_filename" in result["error"]
    assert _sql(runner, f"SELECT * FROM {LIVE}") == [(999, "mine")]
    assert _tables(runner) == [NAME]
    assert {r[0] for r in _records(runner)} <= {NAME}


def test_the_loaders_own_table_is_still_refreshed(kind, uploads, runner):
    # positive control: the rule keys on the loader's column, not on the table existing
    src = make_source(kind, uploads)
    assert run_method(runner, src)["status"] == "success"
    write_good(uploads / "a.csv", ["7,z"])
    result = run_method(runner, src, full_refresh=True)
    assert result["status"] == "success"
    assert _sql(runner, f"SELECT id FROM {LIVE}") == [(7,)]
