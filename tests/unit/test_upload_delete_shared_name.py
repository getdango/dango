"""tests/unit/test_upload_delete_shared_name.py

DELETE /api/sources/<name>/csv-files with two files of one name (WP-166): the delete takes the rows
of the deleted file's own key only (1.0.15 FI-3), never the rows of another file with the same
name. Real DuckDB and the real loader.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from tests.unit.test_g4f2_csv_delete_guard import (
    _client,
    _delete,
    _link,
    _project,
    _stop_patches,  # noqa: F401 - autouse: _client starts patches that must be stopped
    _write,
)

pytestmark = pytest.mark.unit


def _fresh(tmp_path: Path) -> Path:
    """A project whose warehouse has no table yet: the loader makes its own."""
    root = _project(tmp_path)
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    conn.execute('DROP SCHEMA "raw_sales" CASCADE')
    conn.execute("DROP TABLE _dango_file_metadata")
    conn.close()
    (root / "src").mkdir()
    return root


def _sync(root: Path) -> dict[str, Any]:
    config = CSVSourceConfig(directory=root / "src", file_pattern="**/*.csv")
    return CSVLoader(root, root / "data" / "warehouse.duckdb").load("sales", config, "raw_sales")


def _rows(root: Path) -> dict[str, int]:
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        found = conn.execute(
            'SELECT _dango_filename, count(*) FROM "raw_sales"."sales" GROUP BY 1'
        ).fetchall()
    finally:
        conn.close()
    return dict(found)


def _records(root: Path) -> dict[str, str]:
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        found = conn.execute(
            "SELECT file_path, status FROM _dango_file_metadata WHERE source_name = 'sales'"
        ).fetchall()
    finally:
        conn.close()
    return {os.path.relpath(p, root / "src"): s for p, s in found}


def _client_for(root: Path, base: Path | None = None) -> Any:
    return _client(base or root, pattern="**/*.csv", directory="src")


def _two_files_one_name(tmp_path: Path) -> Path:
    """a/c.csv loaded, then b/c.csv added: the loader refuses the sync."""
    root = _fresh(tmp_path)
    _write(root / "src" / "a" / "c.csv", "id,name\n1,x\n2,y\n")
    assert _sync(root)["status"] == "success"
    _write(root / "src" / "b" / "c.csv", "id,name\n3,z\n4,w\n5,v\n")
    assert _sync(root)["status"] == "failed"
    assert _rows(root) == {"c.csv": 2}
    return root


class TestSameNameRowsBelongToTheTrackedFile:
    def test_deleting_the_new_file_keeps_the_loaded_files_rows(self, tmp_path: Path) -> None:
        root = _two_files_one_name(tmp_path)

        resp = _delete(_client_for(root), root / "src" / "b" / "c.csv")

        assert resp.status_code == 200
        assert not (root / "src" / "b" / "c.csv").exists()
        assert (root / "src" / "a" / "c.csv").read_text() == "id,name\n1,x\n2,y\n"
        assert _rows(root) == {"c.csv": 2}
        assert _records(root) == {os.path.join("a", "c.csv"): "loaded"}
        # and the loaded file syncs clean afterwards, with its rows
        assert _sync(root)["status"] == "success"
        assert _rows(root) == {"c.csv": 2}

    def test_deleting_the_loaded_file_removes_its_rows_and_the_new_one_loads_next(
        self, tmp_path: Path
    ) -> None:
        root = _two_files_one_name(tmp_path)

        resp = _delete(_client_for(root), root / "src" / "a" / "c.csv")

        assert resp.status_code == 200
        assert not (root / "src" / "a" / "c.csv").exists()
        assert (root / "src" / "b" / "c.csv").exists()
        assert _rows(root) == {}
        assert os.path.join("a", "c.csv") not in _records(root)
        assert _sync(root)["status"] == "success"
        assert _rows(root) == {"c.csv": 3}

    def test_the_tracked_file_is_found_through_another_spelling_of_the_project_path(
        self, tmp_path: Path
    ) -> None:
        root = _two_files_one_name(tmp_path)
        alias = tmp_path / "alias"
        _link(alias, root, folder=True)

        resp = _delete(_client_for(root, base=alias), alias / "src" / "a" / "c.csv")

        assert resp.status_code == 200
        assert _rows(root) == {}
        assert os.path.join("a", "c.csv") not in _records(root)

    def test_a_moved_files_old_record_does_not_keep_the_rows(self, tmp_path: Path) -> None:
        # a/c.csv moved to b/c.csv: the old record is marked deleted, b/c.csv owns the rows
        root = _fresh(tmp_path)
        _write(root / "src" / "a" / "c.csv", "id,name\n1,x\n2,y\n")
        assert _sync(root)["status"] == "success"
        (root / "src" / "b").mkdir()
        os.replace(root / "src" / "a" / "c.csv", root / "src" / "b" / "c.csv")
        assert _sync(root)["status"] == "success"
        assert _records(root)[os.path.join("a", "c.csv")] == "deleted"

        resp = _delete(_client_for(root), root / "src" / "b" / "c.csv")

        assert resp.status_code == 200
        assert _rows(root) == {}

    def test_rows_of_this_files_key_go_even_without_a_live_record(self, tmp_path: Path) -> None:
        # only a deleted record for this path: the rows still carry this file's key, so they are
        # this file's (before 1.0.15 they stayed, as rows were known only by name)
        root = _two_files_one_name(tmp_path)
        conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
        conn.execute("UPDATE _dango_file_metadata SET status = 'deleted'")
        conn.close()

        resp = _delete(_client_for(root), root / "src" / "a" / "c.csv")

        assert resp.status_code == 200
        assert _rows(root) == {}

    def test_a_tracked_file_the_pattern_no_longer_matches_keeps_its_rows(
        self, tmp_path: Path
    ) -> None:
        # a/c.csv was loaded under **/*.csv; the pattern is now b/*.csv, so a/c.csv is not on
        # the list, but the rows named c.csv are still its rows
        root = _fresh(tmp_path)
        _write(root / "src" / "a" / "c.csv", "id,name\n1,x\n2,y\n")
        assert _sync(root)["status"] == "success"
        _write(root / "src" / "b" / "c.csv", "id,name\n3,z\n")

        client = _client(root, pattern="b/*.csv", directory="src")
        resp = _delete(client, root / "src" / "b" / "c.csv")

        assert resp.status_code == 200
        assert _rows(root) == {"c.csv": 2}
        assert _records(root) == {os.path.join("a", "c.csv"): "loaded"}

    def test_nothing_is_said_about_rows_when_nothing_was_synced(self, tmp_path: Path) -> None:
        root = _fresh(tmp_path)
        _write(root / "src" / "a" / "c.csv", "id,name\n1,x\n")
        _write(root / "src" / "b" / "c.csv", "id,name\n3,z\n")

        resp = _delete(_client_for(root), root / "src" / "b" / "c.csv")

        assert resp.status_code == 200
        assert not (root / "src" / "b" / "c.csv").exists()
        assert resp.json()["message"] == "File deleted: c.csv"

    def test_the_activity_log_and_audit_name_only_the_file(self, tmp_path: Path) -> None:
        root = _two_files_one_name(tmp_path)
        client = _client_for(root)

        with (
            patch("dango.web.routes.upload.append_log_entry") as log,
            patch("dango.web.routes.upload._audit") as audit,
        ):
            kept = _delete(client, root / "src" / "b" / "c.csv")
            gone = _delete(client, root / "src" / "a" / "c.csv")

        assert (kept.status_code, gone.status_code) == (200, 200)
        lines = [c.args[0]["message"] for c in log.call_args_list]
        assert lines == ["Deleted file: c.csv", "Deleted file: c.csv"]
        assert all("rows_kept" not in c.kwargs for c in audit.call_args_list)
