"""tests/unit/test_file_source_discovery_safety.py

Rows are never lost to a skipped, unreadable or moved file, and `**` cannot loop (real DuckDB).
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import duckdb
import pytest
from fastapi import HTTPException

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.file_listing import list_source_files
from dango.platform.local.watcher import FileWatcher
from dango.web.source_file_guard import check_deletable_source_file
from tests.factories.partial_file_source import make_source, run_method

pytestmark = pytest.mark.unit

SRC = "src"
SCHEMA = "raw_src"
BAD = b"id,name\n1,caf\xe9\n"


def _sync(tmp_path: Path, directory: Path, pattern: str = "**/*.csv") -> dict[str, Any]:
    db_path = tmp_path / "data" / "warehouse.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    config = CSVSourceConfig(directory=directory, file_pattern=pattern)
    return CSVLoader(tmp_path, db_path).load(SRC, config, SCHEMA)


def _names(tmp_path: Path) -> list[tuple[str, int]]:
    conn = duckdb.connect(str(tmp_path / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return conn.execute(
            f"SELECT _dango_filename, count(*) FROM {SCHEMA}.{SRC} GROUP BY 1 ORDER BY 1"
        ).fetchall()
    finally:
        conn.close()


def _csv(path: Path, rows: list[str], header: str = "id,name") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    return path


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    made = tmp_path / "csv_data"
    made.mkdir()
    return made


def _moved_file_setup(tmp_path: Path, data_dir: Path) -> None:
    """sales.csv loaded from inbox/, then moved to archive/; other.csv beside it."""
    _csv(data_dir / "inbox" / "sales.csv", ["1,x", "2,y"])
    _csv(data_dir / "other.csv", ["3,z"])
    assert _sync(tmp_path, data_dir)["status"] == "success"
    (data_dir / "archive").mkdir()
    os.rename(data_dir / "inbox" / "sales.csv", data_dir / "archive" / "sales.csv")
    assert _sync(tmp_path, data_dir)["status"] == "success"
    assert _names(tmp_path) == [("other.csv", 1), ("sales.csv", 2)]


class TestRowsOfLeftOutFilesStay:
    def test_moved_file_whose_new_copy_becomes_a_broken_link_keeps_its_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _moved_file_setup(tmp_path, data_dir)
        copy = data_dir / "archive" / "sales.csv"
        copy.unlink()
        copy.symlink_to(data_dir / "missing.csv")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert _names(tmp_path) == [("other.csv", 1), ("sales.csv", 2)]

    def test_moved_file_whose_new_copy_is_binary_keeps_its_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _moved_file_setup(tmp_path, data_dir)
        (data_dir / "archive" / "sales.csv").write_bytes(b"\x00\x01blob\x00" * 40)

        result = _sync(tmp_path, data_dir)

        # nothing else changed, so nothing loaded: the failed file is named in the error
        assert result["status"] == "error"
        assert [f["file"] for f in result["failed_files"]] == ["sales.csv"]
        assert _names(tmp_path) == [("other.csv", 1), ("sales.csv", 2)]

    def test_moved_file_whose_new_copy_is_unreadable_keeps_its_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _moved_file_setup(tmp_path, data_dir)
        (data_dir / "archive" / "sales.csv").write_bytes(BAD)

        result = _sync(tmp_path, data_dir)

        # nothing else changed, so nothing loaded: the failed file is named in the error
        assert result["status"] == "error"
        assert [f["file"] for f in result["failed_files"]] == ["sales.csv"]
        assert _names(tmp_path) == [("other.csv", 1), ("sales.csv", 2)]

    def test_moved_file_whose_new_copy_fails_the_type_check_keeps_its_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "inbox" / "s.csv", ["1,10", "2,20"], header="id,amount")
        assert _sync(tmp_path, data_dir)["status"] == "success"
        (data_dir / "archive").mkdir()
        os.rename(data_dir / "inbox" / "s.csv", data_dir / "archive" / "s.csv")
        _csv(data_dir / "archive" / "s.csv", ["1,abc", "2,def"], header="id,amount")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "error"
        assert _names(tmp_path) == [("s.csv", 2)]

    def test_moved_file_that_loads_replaces_its_rows_once(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _moved_file_setup(tmp_path, data_dir)
        _csv(data_dir / "archive" / "sales.csv", ["1,x", "2,y", "9,new"])
        os.utime(data_dir / "archive" / "sales.csv", (4_000_000_000, 4_000_000_000))

        assert _sync(tmp_path, data_dir)["status"] == "success"
        assert _names(tmp_path) == [("other.csv", 1), ("sales.csv", 3)]

    def test_renamed_project_folder_then_a_broken_link_keeps_the_rows(self, tmp_path: Path) -> None:
        first = tmp_path / "project_a" / "data"
        target = _csv(tmp_path / "elsewhere" / "latest_export.csv", ["1,x", "2,y"])
        _csv(first / "jan.csv", ["3,z"])
        (first / "latest.csv").symlink_to(target)
        assert _sync(tmp_path, first, "*.csv")["status"] == "success"
        os.rename(tmp_path / "project_a", tmp_path / "project_b")
        second = tmp_path / "project_b" / "data"
        assert _sync(tmp_path, second, "*.csv")["status"] == "success"
        target.unlink()

        result = _sync(tmp_path, second, "*.csv")

        assert result["status"] == "partial"
        assert _names(tmp_path) == [("jan.csv", 1), ("latest.csv", 2)]


class TestOnlyFileBecomesALeftOutLink:
    def test_the_only_file_turning_into_a_broken_link_is_named_not_treated_as_all_gone(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        target = _csv(tmp_path / "elsewhere" / "latest.csv", ["1,x", "2,y"])
        (data_dir / "latest.csv").symlink_to(target)
        assert _sync(tmp_path, data_dir, "*.csv")["status"] == "success"
        target.unlink()

        result = _sync(tmp_path, data_dir, "*.csv")

        assert result["status"] == "partial"
        assert "error_type" not in result
        assert _names(tmp_path) == [("latest.csv", 2)]


class TestFullRefreshWithALeftOutFile:
    @pytest.mark.parametrize("kind", ["csv", "local_files"])
    def test_full_refresh_is_refused_and_keeps_rows_of_a_broken_link(
        self, tmp_path: Path, kind: str
    ) -> None:
        directory = tmp_path / "uploads"
        target = _csv(tmp_path / "elsewhere" / "b.csv", ["3,z", "4,w"])
        _csv(directory / "a.csv", ["1,x", "2,y"])
        (directory / "b.csv").symlink_to(target)
        runner = DltPipelineRunner(tmp_path)
        source = make_source(kind, directory)
        assert run_method(runner, source)["status"] == "success"
        target.unlink()

        plain = run_method(runner, source)
        refreshed = run_method(runner, source, full_refresh=True)

        assert plain["status"] == "partial"
        assert refreshed["status"] == "failed"
        conn = duckdb.connect(str(runner.duckdb_path), read_only=True)
        try:
            rows = conn.execute(
                "SELECT _dango_filename, count(*) FROM raw_sales.sales GROUP BY 1 ORDER BY 1"
            ).fetchall()
        finally:
            conn.close()
        assert rows == [("a.csv", 2), ("b.csv", 2)]


class TestDoubleStar:
    def test_two_links_back_to_the_folder_do_not_hang(self, tmp_path: Path) -> None:
        folder = tmp_path / "data"
        _csv(folder / "a.csv", ["1,x"])
        (folder / "loop1").symlink_to(folder, target_is_directory=True)
        (folder / "loop2").symlink_to(folder, target_is_directory=True)
        found: list[Any] = []
        worker = threading.Thread(
            target=lambda: found.append(list_source_files(folder, "**/*.csv", {".csv"})),
            daemon=True,
        )

        worker.start()
        worker.join(timeout=20)

        assert not worker.is_alive(), "listing did not finish"
        assert [os.path.basename(f) for f in found[0].files] == ["a.csv"]

    def test_results_are_sorted_and_reach_every_level(self, tmp_path: Path) -> None:
        folder = tmp_path / "data"
        for rel in ("b.csv", "z/c.csv", "z/y/d.csv", "a.csv", ".hidden/e.csv"):
            _csv(folder / rel, ["1,x"])

        listing = list_source_files(folder, "**/*.csv", {".csv"})

        assert [os.path.relpath(f, folder) for f in listing.files] == [
            "a.csv",
            "b.csv",
            os.path.join("z", "c.csv"),
            os.path.join("z", "y", "d.csv"),
        ]

    def test_one_level_pattern_keeps_the_old_one_level_match(self, tmp_path: Path) -> None:
        folder = tmp_path / "data"
        for rel in ("root.csv", "one/f.csv", "one/two/g.csv"):
            _csv(folder / rel, ["1,x"])

        listing = list_source_files(folder, "*/*.csv", {".csv"})

        assert [os.path.relpath(f, folder) for f in listing.files] == [os.path.join("one", "f.csv")]


class TestWatcherScope:
    def test_other_watch_targets_keep_the_dot_folder_rule(self, tmp_path: Path) -> None:
        config_dir = tmp_path / ".dango"
        config_dir.mkdir()
        watcher = FileWatcher(lambda event: None, watch_patterns={"sources.yml"})
        watcher.watch_directory(config_dir, recursive=False)

        assert not watcher.handler._should_process_file(str(config_dir / "sources.yml"))


class TestDeleteGuard:
    def _check(self, tmp_path: Path, directory: Path, name: str, pattern: str) -> Path:
        return check_deletable_source_file(
            directory / name,
            source_dir=directory.resolve(),
            file_pattern=pattern,
            project_root=tmp_path.resolve(),
            warehouse_path=(tmp_path / "data" / "warehouse.duckdb").resolve(),
        )

    def test_files_the_listing_leaves_out_stay_deletable(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "real.csv", ["1,x"])
        _csv(data_dir / "~$real.csv", ["1,x"])
        (data_dir / "link.csv").symlink_to(data_dir / "real.csv")
        for name in ("real.csv", "~$real.csv", "link.csv"):
            # WP-166: the link itself is what is removed, never the file it points to
            assert self._check(tmp_path, data_dir, name, "*.csv").path.name == name

    def test_a_deeper_file_is_deletable_only_when_the_pattern_reaches_it(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "sub" / "deep.csv", ["1,x"])

        assert self._check(tmp_path, data_dir, "sub/deep.csv", "**/*.csv").path.name == "deep.csv"
        with pytest.raises(HTTPException):
            self._check(tmp_path, data_dir, "sub/deep.csv", "*.csv")
