"""tests/unit/test_file_keys_route.py

The upload page by key (1.0.15 FI-3): DELETE /api/sources/<name>/csv-files deletes the file's rows
and records by its key (``_dango_file_path``), after filling and rebasing the source's keys as a
plain sync would; the file list joins files and records by key. Real DuckDB and the real loader.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
import yaml

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from tests.unit.test_g4f2_csv_delete_guard import (
    _client,
    _delete,
    _link,
    _stop_patches,  # noqa: F401 - autouse: _client starts patches that must be stopped
    _write,
)
from tests.unit.test_upload_delete_shared_name import _client_for, _fresh, _sync

pytestmark = pytest.mark.unit

_DB = ("data", "warehouse.duckdb")


def _query(root: Path, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(root.joinpath(*_DB)), read_only=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _fresh_in(folder: Path) -> Path:
    folder.mkdir()
    return _fresh(folder)


def _keyed_rows(root: Path) -> dict[str, int]:
    found = _query(root, 'SELECT _dango_file_path, count(*) FROM "raw_sales"."sales" GROUP BY 1')
    return dict(found)


def _live(root: Path) -> dict[str, tuple[str, int]]:
    """key -> (file name, rows_loaded) of the live records."""
    found = _query(
        root,
        "SELECT file_key, file_path, rows_loaded FROM _dango_file_metadata "
        "WHERE source_name = 'sales' AND status != 'deleted'",
    )
    return {k: (os.path.basename(p), n) for k, p, n in found}


def _as_older_version(root: Path) -> None:
    """The warehouse as 1.0.14 leaves it: no row key column, no record keys."""
    conn = duckdb.connect(str(root.joinpath(*_DB)))
    conn.execute('ALTER TABLE "raw_sales"."sales" DROP COLUMN _dango_file_path')
    conn.execute("UPDATE _dango_file_metadata SET file_key = NULL")
    conn.close()


def _two_live_records_of_one_name(tmp_path: Path) -> Path:
    """b/c.csv loaded; moved to a/c.csv with a link at b/c.csv to it; then the project moved.

    The link now points at the old project's a/c.csv, which is gone. The sync loads a/c.csv and
    keeps b/c.csv's record and rows (a listed link that cannot be followed keeps its rows): two
    live records of the name c.csv, each with its own rows (gate 1 seed 10295)."""
    first = _fresh_in(tmp_path / "one")
    _write(first / "src" / "b" / "c.csv", "id,name\n1,x\n2,y\n")
    assert _sync(first)["status"] == "success"
    (first / "src" / "a").mkdir()
    os.replace(first / "src" / "b" / "c.csv", first / "src" / "a" / "c.csv")
    _write(first / "src" / "a" / "c.csv", "id,name\n3,z\n4,w\n5,v\n")
    _link(first / "src" / "b" / "c.csv", first / "src" / "a" / "c.csv")
    root = tmp_path / "two"
    os.replace(first, root)
    assert _sync(root)["status"] == "partial"
    assert _keyed_rows(root) == {"a/c.csv": 3, "b/c.csv": 2}
    assert _live(root) == {"a/c.csv": ("c.csv", 3), "b/c.csv": ("c.csv", 2)}
    return root


def test_deleting_one_of_two_live_files_of_a_name_takes_only_its_own_rows(
    tmp_path: Path,
) -> None:
    root = _two_live_records_of_one_name(tmp_path)

    resp = _delete(_client_for(root), root / "src" / "a" / "c.csv")

    assert resp.status_code == 200
    assert not (root / "src" / "a" / "c.csv").exists()
    assert _keyed_rows(root) == {"b/c.csv": 2}
    assert _live(root) == {"b/c.csv": ("c.csv", 2)}
    # the next sync agrees with the records (no stale rows to refuse on)
    assert _sync(root)["status"] == "partial"  # the link still cannot be followed
    assert _keyed_rows(root) == {"b/c.csv": 2}


def test_a_gone_file_sharing_a_name_with_an_unchanged_file_loses_its_rows(
    tmp_path: Path,
) -> None:
    root = _two_live_records_of_one_name(tmp_path)
    os.unlink(root / "src" / "b" / "c.csv")  # the link goes: b/c.csv is a gone file

    result = _sync(root)

    assert result["status"] == "success"
    assert _keyed_rows(root) == {"a/c.csv": 3}
    assert _live(root) == {"a/c.csv": ("c.csv", 3)}
    assert _sync(root)["status"] == "success"


def test_an_unfilled_source_is_filled_and_the_file_deleted_by_key(tmp_path: Path) -> None:
    root = _fresh(tmp_path)
    _write(root / "src" / "a" / "x.csv", "id,name\n1,x\n2,y\n")
    _write(root / "src" / "b" / "y.csv", "id,name\n3,z\n")
    assert _sync(root)["status"] == "success"
    _as_older_version(root)

    resp = _delete(_client_for(root), root / "src" / "a" / "x.csv")

    assert resp.status_code == 200
    assert not (root / "src" / "a" / "x.csv").exists()
    assert _keyed_rows(root) == {"b/y.csv": 1}
    assert _live(root) == {"b/y.csv": ("y.csv", 1)}
    assert _sync(root)["status"] == "success"
    assert _keyed_rows(root) == {"b/y.csv": 1}


def test_a_refused_fill_keeps_the_file_and_its_rows(tmp_path: Path) -> None:
    root = _fresh(tmp_path)
    _write(root / "src" / "a" / "x.csv", "id,name\n1,x\n2,y\n")
    _write(root / "src" / "b" / "y.csv", "id,name\n3,z\n")
    assert _sync(root)["status"] == "success"
    _as_older_version(root)
    conn = duckdb.connect(str(root.joinpath(*_DB)))
    conn.execute('DELETE FROM "raw_sales"."sales" WHERE id = 3')  # a hand delete (R1)
    conn.close()

    resp = _delete(_client_for(root), root / "src" / "a" / "x.csv")

    assert resp.status_code == 409
    assert "--full-refresh" in resp.json()["detail"]
    assert "not deleted" in resp.json()["detail"]
    assert (root / "src" / "a" / "x.csv").exists()
    found = _query(root, 'SELECT _dango_filename, count(*) FROM "raw_sales"."sales" GROUP BY 1')
    assert dict(found) == {"x.csv": 2}
    assert len(_query(root, "SELECT * FROM _dango_file_metadata WHERE status != 'deleted'")) == 2


def test_a_changed_folder_setting_is_rebased_before_the_delete(tmp_path: Path) -> None:
    # src/x.csv was keyed x.csv under `directory: src`; with `directory: src/sub`, src/sub/x.csv
    # has the key x.csv: the old key must not take src/x.csv's rows with it
    root = _fresh(tmp_path)
    _write(root / "src" / "x.csv", "id,name\n1,x\n2,y\n")
    _write(root / "src" / "sub" / "y.csv", "id,name\n3,z\n")
    assert _sync(root)["status"] == "success"
    _write(root / "src" / "sub" / "x.csv", "id,name\n4,w\n5,v\n6,u\n")

    client = _client(root, pattern="*.csv", directory="src/sub")
    resp = _delete(client, root / "src" / "sub" / "x.csv")

    assert resp.status_code == 200
    rows = _keyed_rows(root)
    assert rows == {str(root / "src" / "x.csv"): 2, "y.csv": 1}


def _list(root: Path, directory: str = "src", pattern: str = "**/*.csv") -> list[dict[str, Any]]:
    (root / ".dango").mkdir(exist_ok=True)
    sources = {
        "sources": [
            {
                "name": "sales",
                "type": "csv",
                "csv": {"directory": directory, "file_pattern": pattern},
            }
        ]
    }
    (root / ".dango" / "sources.yml").write_text(yaml.safe_dump(sources))
    client = _client(root, source_type="csv", pattern=pattern, directory=directory)
    with patch("dango.web.routes.upload.get_duckdb_path", return_value=root.joinpath(*_DB)):
        resp = client.get(
            "/api/sources/sales/csv-files", headers={"X-Requested-With": "XMLHttpRequest"}
        )
    assert resp.status_code == 200
    return resp.json()["files"]


def test_the_list_of_a_copied_project_shows_its_files_as_loaded(tmp_path: Path) -> None:
    root = _fresh_in(tmp_path / "one")
    _write(root / "src" / "a" / "x.csv", "id,name\n1,x\n2,y\n")
    _write(root / "src" / "b" / "y.csv", "id,name\n3,z\n")
    assert _sync(root)["status"] == "success"
    copy = tmp_path / "two"
    shutil.copytree(root, copy, symlinks=True)

    files = _list(copy)

    on_disk = {os.path.relpath(f["path"], copy / "src"): f for f in files if f["on_disk"]}
    assert set(on_disk) == {os.path.join("a", "x.csv"), os.path.join("b", "y.csv")}
    assert all(f["loaded"] for f in on_disk.values())
    assert on_disk[os.path.join("a", "x.csv")]["rows_loaded"] == 2
    assert [f for f in files if not f["on_disk"]] == []


def test_the_list_names_a_gone_file_by_its_record(tmp_path: Path) -> None:
    root = _fresh(tmp_path)
    _write(root / "src" / "a" / "x.csv", "id,name\n1,x\n2,y\n")
    _write(root / "src" / "b" / "y.csv", "id,name\n3,z\n")
    assert _sync(root)["status"] == "success"
    os.unlink(root / "src" / "b" / "y.csv")

    files = _list(root)

    gone = [f for f in files if not f["on_disk"]]
    assert [(os.path.basename(f["path"]), f["status"]) for f in gone] == [("y.csv", "file_deleted")]
    assert [f["loaded"] for f in files if f["on_disk"]] == [True]


def test_the_copied_list_of_an_unsynced_warehouse_still_reads(tmp_path: Path) -> None:
    # an older version's records (no file_key column): the list joins by the path's key
    root = _fresh_in(tmp_path / "one")
    _write(root / "src" / "a" / "x.csv", "id,name\n1,x\n2,y\n")
    assert _sync(root)["status"] == "success"
    conn = duckdb.connect(str(root.joinpath(*_DB)))
    conn.execute("ALTER TABLE _dango_file_metadata DROP COLUMN file_key")
    conn.close()

    files = _list(root)

    assert [(f["on_disk"], f["loaded"]) for f in files] == [(True, True)]


def _config(root: Path) -> CSVSourceConfig:
    return CSVSourceConfig(directory=root / "src", file_pattern="**/*.csv")


def test_the_loader_and_the_route_agree_on_a_files_key(tmp_path: Path) -> None:
    # the key the route deletes by is the key the loader wrote
    root = _fresh(tmp_path)
    _write(root / "src" / "deep" / "er" / "x.csv", "id,name\n1,x\n")
    loader = CSVLoader(root, root.joinpath(*_DB))
    assert loader.load("sales", _config(root), "raw_sales")["status"] == "success"

    resp = _delete(_client_for(root), root / "src" / "deep" / "er" / "x.csv")

    assert resp.status_code == 200
    assert _keyed_rows(root) == {}
    assert _live(root) == {}


def test_a_broken_link_says_its_rows_were_kept_only_when_it_has_rows(tmp_path: Path) -> None:
    # b/c.csv is a link that cannot be followed and was never loaded; a/c.csv (same name) was
    root = _fresh(tmp_path)
    _write(root / "src" / "a" / "c.csv", "id,name\n1,x\n")
    _write(root / "src" / "b" / "d.csv", "id,name\n2,y\n")
    assert _sync(root)["status"] == "success"
    _link(root / "src" / "b" / "c.csv", root / "nowhere.csv")
    os.unlink(root / "src" / "b" / "d.csv")
    _link(root / "src" / "b" / "d.csv", root / "nowhere.csv")  # loaded, now a broken link

    result = _sync(root)

    reasons = {f["file"]: f["reason"] for f in result["failed_files"]}
    assert "kept" not in reasons["c.csv"]
    assert "its earlier rows were kept" in reasons["d.csv"]
    assert _keyed_rows(root) == {"a/c.csv": 1, "b/d.csv": 1}


def test_a_delete_spelled_in_another_letter_case_never_succeeds_with_the_rows_left(
    tmp_path: Path,
) -> None:
    """``Sub/C.csv`` for ``sub/c.csv``: where the request reaches the file (Windows, whose paths
    compare without case), the delete takes the rows of the key the loader gave the file;
    elsewhere it is refused or not found, with the file and its rows kept."""
    root = _fresh_in(tmp_path / "p")
    _write(root / "src" / "sub" / "c.csv", "id,name\n1,x\n")
    assert _sync(root)["status"] == "success"

    resp = _delete(_client_for(root), root / "src" / "Sub" / "C.csv")

    if resp.status_code == 200:
        assert not (root / "src" / "sub" / "c.csv").exists()
        assert _keyed_rows(root) == {}
        assert _live(root) == {}
    else:
        assert resp.status_code in (403, 404), resp.text
        assert (root / "src" / "sub" / "c.csv").exists()
        assert _keyed_rows(root) == {"sub/c.csv": 1}
