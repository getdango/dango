"""tests/unit/test_csv_loader_build_table.py

CSVLoader.load() can load into another table and record the files under another name (real DuckDB).
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from tests.factories.partial_file_source import NAME, SCHEMA, bump_mtime, write_good

pytestmark = pytest.mark.unit

BUILD = "sales_build_0123abcd_pre_refresh_backup"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "uploads").mkdir()
    return tmp_path


def _load(project: Path, **kwargs) -> dict:
    loader = CSVLoader(project, project / "data" / "warehouse.duckdb")
    config = CSVSourceConfig(directory=project / "uploads", file_pattern="*.csv")
    return loader.load(source_name=NAME, config=config, target_schema=SCHEMA, **kwargs)


def _rows(project: Path, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _tables(project: Path) -> list[str]:
    rows = _rows(
        project,
        f"SELECT table_name FROM information_schema.tables WHERE table_schema = '{SCHEMA}' "
        "ORDER BY 1",
    )
    return [r[0] for r in rows]


def _records(project: Path) -> list[tuple]:
    return _rows(
        project,
        "SELECT source_name, file_path, rows_loaded FROM _dango_file_metadata ORDER BY 1, 2",
    )


def test_files_load_into_the_named_table_and_are_recorded_under_the_given_name(project):
    write_good(project / "uploads" / "a.csv", ["1,a", "2,a"])
    assert _load(project)["status"] == "success"
    write_good(project / "uploads" / "b.csv", ["3,b"])
    bump_mtime(project / "uploads" / "a.csv")
    live_before = _rows(project, f"SELECT id FROM {SCHEMA}.{NAME} ORDER BY 1")
    records_before = _records(project)

    result = _load(project, table_name=BUILD, record_as=BUILD)

    assert result["status"] == "success"
    assert result["total_rows"] == 3
    assert result["new"] == 2  # nothing is recorded under the build name yet
    assert _rows(project, f"SELECT id FROM {SCHEMA}.{BUILD} ORDER BY 1") == [(1,), (2,), (3,)]
    assert _rows(project, f"SELECT id FROM {SCHEMA}.{NAME} ORDER BY 1") == live_before
    built = [r for r in _records(project) if r[0] == BUILD]
    assert [(Path(f).name, n) for _s, f, n in built] == [("a.csv", 2), ("b.csv", 1)]
    assert [r for r in _records(project) if r[0] == NAME] == records_before
    assert sorted(_tables(project)) == sorted([NAME, BUILD])


def test_an_updated_file_in_the_named_table_is_recorded_under_the_given_name(project):
    write_good(project / "uploads" / "a.csv", ["1,a"])
    assert _load(project, table_name=BUILD, record_as=BUILD)["status"] == "success"
    write_good(project / "uploads" / "a.csv", ["1,a", "2,a"])
    bump_mtime(project / "uploads" / "a.csv")

    result = _load(project, table_name=BUILD, record_as=BUILD)

    assert result["updated"] == 1
    assert [(s, n) for s, _f, n in _records(project)] == [(BUILD, 2)]
    assert _tables(project) == [BUILD]


def test_messages_name_the_source_not_the_build_table(project, capsys):
    write_good(project / "uploads" / "a.csv", ["1,a"])
    assert _load(project, table_name=BUILD, record_as=BUILD)["status"] == "success"
    # a file with other columns, loaded into the table that now exists
    (project / "uploads" / "b.csv").write_text("id,other\n3,x\n", encoding="utf-8")

    result = _load(project, table_name=BUILD, record_as=BUILD)

    assert result["status"] == "error"
    shown = capsys.readouterr().out + result["error"]
    assert f"dango source remove {NAME}" in shown
    assert "_build_" not in shown


def test_a_schema_in_other_letter_case_is_found(project):
    conn = duckdb.connect(str(project / "data" / "warehouse.duckdb"))
    conn.execute('CREATE SCHEMA "Raw_Sales"')
    conn.close()
    write_good(project / "uploads" / "a.csv", ["1,a", "2,a"])
    assert _load(project)["status"] == "success"
    write_good(project / "uploads" / "b.csv", ["3,b"])

    result = _load(project)

    assert result["status"] == "success"
    assert result["total_rows"] == 3
