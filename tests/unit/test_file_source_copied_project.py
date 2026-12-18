"""tests/unit/test_file_source_copied_project.py

A project folder copied (e.g. `shop` to `shop-dev`) keeps its warehouse, whose file records name the
original project's files. A sync in the copy loads the copy's files in their place, without touching
the original, and the records-versus-rows check and the rule for deleting rows by name still hold.
Real DuckDB, both file source types.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.partial_file_source import NAME, SCHEMA, bump_mtime, run_method, write_good

pytestmark = pytest.mark.unit

LIVE = f"{SCHEMA}.{NAME}"
FOLDER = Path("data") / "uploads" / NAME


@pytest.fixture(params=["csv", "local_files"])
def kind(request) -> str:
    return request.param


def _source(kind: str, pattern: str = "*.csv") -> DataSource:
    """A source over the project's own upload folder (a relative directory, as the wizard writes)."""
    if kind == "csv":
        return DataSource(
            name=NAME,
            type=SourceType.CSV,
            csv=CSVSourceConfig(directory=FOLDER, file_pattern=pattern),
        )
    files = LocalFilesSourceConfig(directory=FOLDER, file_pattern=pattern)
    return DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=files)


def _sql(root: Path, *statements: str) -> list[tuple]:
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    try:
        rows: list[tuple] = []
        for statement in statements:
            rows = conn.execute(statement).fetchall()
        return rows
    finally:
        conn.close()


def _ids(root: Path) -> list[int]:
    return [r[0] for r in _sql(root, f"SELECT id FROM {LIVE} ORDER BY id")]


def _live_records(root: Path) -> list[str]:
    rows = _sql(
        root,
        f"SELECT file_path FROM _dango_file_metadata WHERE source_name = '{NAME}' "
        "AND status <> 'deleted' ORDER BY 1",
    )
    return [r[0] for r in rows]


def _shop(tmp_path: Path, kind: str) -> Path:
    shop = tmp_path / "shop"
    folder = shop / FOLDER
    folder.mkdir(parents=True)
    write_good(folder / "a.csv", ["1,a", "2,a"])
    write_good(folder / "b.csv", ["3,b"])
    assert run_method(DltPipelineRunner(shop), _source(kind))["status"] == "success"
    return shop


@pytest.mark.parametrize("keep_times", [True, False], ids=["copy2", "copy"])
def test_a_copied_project_syncs_its_own_files(tmp_path: Path, kind: str, keep_times: bool) -> None:
    shop = _shop(tmp_path, kind)
    original = _sql(shop, f"SELECT * FROM {LIVE} ORDER BY id")
    dev = tmp_path / "shop-dev"
    shutil.copytree(shop, dev, copy_function=shutil.copy2 if keep_times else shutil.copy)

    result = run_method(DltPipelineRunner(dev), _source(kind))

    assert result["status"] == "success", result.get("error")
    assert _ids(dev) == [1, 2, 3]  # every row once
    assert _live_records(dev) == [str(dev / FOLDER / "a.csv"), str(dev / FOLDER / "b.csv")]
    # the original project is not touched
    assert _sql(shop, f"SELECT * FROM {LIVE} ORDER BY id") == original
    assert _live_records(shop) == [str(shop / FOLDER / "a.csv"), str(shop / FOLDER / "b.csv")]
    # and the copy goes on as usual: a changed file is loaded again, an unchanged one is skipped
    write_good(dev / FOLDER / "b.csv", ["3,b", "4,b"])
    bump_mtime(dev / FOLDER / "b.csv")
    again = run_method(DltPipelineRunner(dev), _source(kind))
    assert again["status"] == "success", again.get("error")
    assert (again["updated"], again["skipped"]) == (1, 1)
    assert _ids(dev) == [1, 2, 3, 4]


def test_a_copy_whose_rows_disagree_with_the_records_is_still_refused(
    tmp_path: Path, kind: str
) -> None:
    """The records-versus-rows check runs first, as in any project."""
    shop = _shop(tmp_path, kind)
    dev = tmp_path / "shop-dev"
    shutil.copytree(shop, dev)
    _sql(dev, f"DELETE FROM {LIVE} WHERE id = 1")

    result = run_method(DltPipelineRunner(dev), _source(kind))

    assert result["status"] == "error"
    assert "do not match the files recorded" in result["error"] and "a.csv" in result["error"]
    assert _ids(dev) == [2, 3]


def test_control_a_same_named_file_still_in_the_sources_folder_is_still_refused(
    tmp_path: Path, kind: str
) -> None:
    """A loaded file the pattern no longer matches, still in the folder: two files, one name."""
    shop = _shop(tmp_path, kind)
    (shop / FOLDER / "sub").mkdir()
    write_good(shop / FOLDER / "sub" / "a.csv", ["9,z"])

    result = run_method(DltPipelineRunner(shop), _source(kind, "sub/*.csv"))

    assert result["status"] == "failed"
    assert "Multiple files share the same file name: a.csv" in result["error"]
    assert _ids(shop) == [1, 2, 3]
