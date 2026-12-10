"""tests/unit/test_file_refresh_leftover_notes.py

Tables a stopped file full refresh leaves behind are named for what they are (sync and db status).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.file_refresh import begin_full_refresh, recorded_builds
from tests.factories.custom_dataset_projects import db_status
from tests.factories.dlt_state_projects import isolate_home, write_sources

pytestmark = pytest.mark.unit

NAME = "orders"
SCHEMA = f"raw_{NAME}"
OLD_BACKUP = f"{NAME}_pre_refresh_backup"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "p1"
    folder = project / "data" / "uploads" / NAME
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("id,item\n1,a\n2,b\n", encoding="utf-8")
    (folder / "b.csv").write_text("id,item\n3,c\n", encoding="utf-8")
    entry: dict[str, Any] = {
        "name": NAME,
        "type": "csv",
        "csv": {"directory": str(folder), "file_pattern": "*.csv"},
    }
    write_sources(project, entry)
    return project


def _source(root: Path) -> DataSource:
    cfg = CSVSourceConfig(directory=root / "data" / "uploads" / NAME, file_pattern="*.csv")
    return DataSource(name=NAME, type=SourceType.CSV, csv=cfg)


def _sync(root: Path, **kw: Any) -> dict[str, Any]:
    return DltPipelineRunner(root)._run_csv_source(_source(root), **kw)


def _sql(root: Path, sql: str) -> list[tuple]:
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def _left_by_an_older_version(root: Path) -> None:
    """What a hard-killed full refresh before 1.0.15 left: the live table renamed away."""
    assert _sync(root)["status"] == "success"
    _sql(root, f"ALTER TABLE {SCHEMA}.{NAME} RENAME TO {OLD_BACKUP}")


def _left_by_a_stopped_refresh(root: Path) -> str:
    """What a full refresh hard-killed after its load and before its swap leaves."""
    assert _sync(root)["status"] == "success"
    db = root / "data" / "warehouse.duckdb"
    refresh = begin_full_refresh(
        project_root=root,
        duckdb_path=db,
        source_name=NAME,
        target_schema=SCHEMA,
        label="csv",
        pre_refresh_rows=None,
    )
    assert not isinstance(refresh, dict)
    loaded = CSVLoader(root, db).load(
        source_name=NAME,
        config=_source(root).csv,
        target_schema=SCHEMA,
        table_name=refresh.build_name,
        record_as=refresh.build_name,
    )
    assert loaded["status"] == "success"
    assert recorded_builds(root, NAME) == [refresh.build_name]
    return refresh.build_name


# --- A plain sync when the live table is gone --------------------------------------------------


def test_plain_sync_names_the_backup_when_the_live_table_is_missing(root: Path) -> None:
    _left_by_an_older_version(root)

    result = _sync(root)

    assert result["status"] != "success"
    error = result["error"]
    assert "No files found" not in error
    assert f"{SCHEMA}.{NAME} does not exist" in error
    assert f"{SCHEMA}.{OLD_BACKUP}" in error
    assert f"dango sync {NAME} --full-refresh" in error
    assert _sql(root, f"SELECT COUNT(*) FROM {SCHEMA}.{OLD_BACKUP}") == [(3,)]  # untouched


def test_plain_sync_says_the_table_is_missing_when_there_is_no_backup(root: Path) -> None:
    assert _sync(root)["status"] == "success"
    _sql(root, f"DROP TABLE {SCHEMA}.{NAME}")

    error = _sync(root)["error"]

    assert f"{SCHEMA}.{NAME} does not exist" in error
    assert "2 file(s)" in error
    assert "pre_refresh_backup" not in error
    assert f"dango sync {NAME} --full-refresh" in error


def test_plain_sync_does_not_offer_a_stopped_build_as_the_lost_rows(root: Path) -> None:
    build = _left_by_a_stopped_refresh(root)  # a half-done 1.0.15 build, named in the record
    _sql(root, f"DROP TABLE {SCHEMA}.{NAME}")

    error = _sync(root)["error"]

    assert f"{SCHEMA}.{NAME} does not exist" in error
    assert build not in error  # its rows are a load that never finished, not the old data
    assert f"dango sync {NAME} --full-refresh" in error


def test_the_full_refresh_the_message_suggests_loads_the_files_again(root: Path) -> None:
    _left_by_an_older_version(root)

    assert _sync(root, full_refresh=True)["status"] == "success"

    assert _sql(root, f"SELECT COUNT(*) FROM {SCHEMA}.{NAME}") == [(3,)]
    assert _sql(root, f"SELECT COUNT(*) FROM {SCHEMA}.{OLD_BACKUP}") == [(3,)]  # kept


def test_a_folder_with_no_files_still_says_no_files_found(root: Path) -> None:
    for f in (root / "data" / "uploads" / NAME).iterdir():
        f.unlink()

    assert _sync(root)["error"] == "No files found to load"


# --- dango db status ---------------------------------------------------------------------------


def _row(output: str, table: str) -> str:
    rows = [line for line in output.splitlines() if f" {table} " in line]
    assert rows, output
    return rows[0]


def test_db_status_marks_a_stopped_refresh_build(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = _left_by_a_stopped_refresh(root)

    result = db_status(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "✅" not in _row(result.output, build)
    assert "✅" in _row(result.output, NAME)
    text = " ".join(result.output.split())
    assert f"{SCHEMA}.{build} was left by a full refresh that was stopped" in text
    assert f"dango sync {NAME} --full-refresh" in text


def test_db_status_marks_an_older_backup_and_a_missing_live_table(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _left_by_an_older_version(root)

    result = db_status(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "✅" not in _row(result.output, OLD_BACKUP)
    text = " ".join(result.output.split())
    assert f"{SCHEMA}.{OLD_BACKUP} was kept by an earlier full refresh" in text
    assert f"{SCHEMA}.{NAME} does not exist" in text
    assert f"dango sync {NAME} --full-refresh" in text


def test_db_status_does_not_call_a_user_table_with_the_suffix_a_build(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _sync(root)["status"] == "success"
    lookalike = f"{NAME}_build_0123abcd_pre_refresh_backup"  # not on the build record
    _sql(root, f"CREATE TABLE {SCHEMA}.{lookalike} AS SELECT 1 AS x")

    result = db_status(root, monkeypatch)

    text = " ".join(result.output.split())
    assert f"{SCHEMA}.{lookalike} was left by a full refresh that was stopped" not in text
    assert f"{SCHEMA}.{lookalike} was kept by an earlier full refresh" in text


def test_db_status_without_leftovers_prints_no_note(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _sync(root)["status"] == "success"

    result = db_status(root, monkeypatch)

    assert "full refresh" not in result.output
    assert "✅" in _row(result.output, NAME)
