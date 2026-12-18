"""tests/unit/test_file_source_discovery.py

Which files a csv / local_files source picks up, and how an unreadable or odd entry is handled.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from dango.platform.local.watcher import FileWatcher

pytestmark = pytest.mark.unit

SRC = "src"
SCHEMA = "raw_src"


def _loader(tmp_path: Path, data_dir: Path, pattern: str = "*.csv") -> tuple[CSVLoader, Any]:
    db_path = tmp_path / "data" / "warehouse.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return CSVLoader(tmp_path, db_path), CSVSourceConfig(directory=data_dir, file_pattern=pattern)


def _sync(tmp_path: Path, data_dir: Path, pattern: str = "*.csv") -> dict[str, Any]:
    loader, config = _loader(tmp_path, data_dir, pattern)
    return loader.load(SRC, config, SCHEMA)


def _names(tmp_path: Path) -> list[tuple[str, int]]:
    """(file name, row count) in the loaded table."""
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


class TestUnreadableFile:
    def test_cp1252_file_in_the_middle_gives_partial(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "a.csv", ["1,x", "2,y"])
        (data_dir / "b.csv").write_bytes(b"id,name\n1,caf\xe9\n2,na\xefve\n")
        _csv(data_dir / "c.csv", ["3,z"])

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert _names(tmp_path) == [("a.csv", 2), ("c.csv", 1)]

    def test_unreadable_file_first_in_the_folder_gives_partial(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        (data_dir / "a_bad.csv").write_bytes(b"id,name\n1,caf\xe9\n")
        _csv(data_dir / "b.csv", ["1,x"])

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["a_bad.csv"]
        assert _names(tmp_path) == [("b.csv", 1)]

    def test_new_unreadable_file_does_not_block_a_later_good_file(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        (data_dir / "b.csv").write_bytes(b"id,name\n1,caf\xe9\n")
        _csv(data_dir / "c.csv", ["2,y"])

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert _names(tmp_path) == [("a.csv", 1), ("c.csv", 1)]

    def test_only_unreadable_files_is_an_error_naming_them(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        (data_dir / "a.csv").write_bytes(b"id,name\n1,caf\xe9\n")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "error"
        assert "a.csv" in result["error"]

    def test_a_loaded_file_that_turns_unreadable_keeps_its_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x", "2,y"])
        _csv(data_dir / "b.csv", ["3,z"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        (data_dir / "b.csv").write_bytes(b"id,name\n3,caf\xe9\n4,more data\n")
        os.utime(data_dir / "b.csv", (4_000_000_000, 4_000_000_000))

        result = _sync(tmp_path, data_dir)

        # nothing was loaded this sync: the same "error naming the file" as any failed update
        assert result["status"] == "error"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert "b.csv" in result["error"]
        assert _names(tmp_path) == [("a.csv", 2), ("b.csv", 1)]


class TestNonDataFiles:
    def test_excel_lock_file_is_skipped(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        _csv(data_dir / "~$a.csv", ["owner"], header="owner_name")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        assert "failed_files" not in result
        assert _names(tmp_path) == [("a.csv", 1)]

    def test_nul_bytes_in_a_cell_do_not_keep_a_file_out(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        (data_dir / "b.csv").write_bytes(b"id,name\n2,pad\x00\x00\n")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        assert [f for f, _n in _names(tmp_path)] == ["a.csv", "b.csv"]

    def test_binary_file_is_unreadable_and_never_printed_as_a_column(
        self, tmp_path: Path, data_dir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        (data_dir / "b.csv").write_bytes(b"\x00\x01binary\x00\x00blob\x00" * 20)

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert _names(tmp_path) == [("a.csv", 1)]
        shown = capsys.readouterr().out + result["error"]
        assert "\x00" not in shown and "binary" not in shown

    def test_utf16_without_a_mark_does_not_block_the_source(
        self, tmp_path: Path, data_dir: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        (data_dir / "b.csv").write_bytes("id,name\n1,y\n".encode("utf-16-le"))

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert "\x00" not in capsys.readouterr().out + result["error"]
        assert _names(tmp_path) == [("a.csv", 1)]

    def test_utf16_file_is_reported_not_silently_skipped(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        (data_dir / "b.csv").write_bytes("id,name\n1,y\n".encode("utf-16"))

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]

    def test_folder_named_like_a_file_is_not_a_file(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        (data_dir / "archive.csv").mkdir()

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        assert _names(tmp_path) == [("a.csv", 1)]

    def test_watcher_ignores_lock_files(self, tmp_path: Path) -> None:
        watcher = FileWatcher(lambda event: None)
        watcher.watch_directory(tmp_path, data_files=True)
        assert watcher.handler._should_process_file(str(tmp_path / "a.csv"))
        assert not watcher.handler._should_process_file(str(tmp_path / "~$a.csv"))

    def test_watcher_looks_for_dot_folders_only_below_the_source_directory(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / ".work" / "project" / "data"
        root.mkdir(parents=True)
        (root / ".hidden").mkdir()
        watcher = FileWatcher(lambda event: None)
        watcher.watch_directory(root, data_files=True)

        assert watcher.handler._should_process_file(str(root / "a.csv"))
        assert watcher.handler._should_process_file(str(root / "sub" / "a.csv"))
        assert not watcher.handler._should_process_file(str(root / ".hidden" / "a.csv"))
        assert not watcher.handler._should_process_file(str(root / ".a.csv"))


class TestSymlinks:
    @staticmethod
    def _link(link: Path, target: Path) -> None:
        link.symlink_to(target)

    def test_symlink_beside_its_target_loads_once_and_keeps_the_real_file(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "z_real.csv", ["1,x", "2,y"])
        self._link(data_dir / "a_latest.csv", data_dir / "z_real.csv")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        assert _names(tmp_path) == [("z_real.csv", 2)]

    def test_rows_already_loaded_twice_are_cleaned_up_by_the_next_sync(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "real.csv", ["1,x", "2,y"])
        self._link(data_dir / "latest.csv", data_dir / "real.csv")
        # The old behaviour: both names loaded, so both are on record
        assert _sync(tmp_path, data_dir, "latest.csv")["status"] == "success"
        assert _sync(tmp_path, data_dir, "real.csv")["status"] in ("success", "partial", "error")

        result = _sync(tmp_path, data_dir)

        assert result["status"] in ("success", "partial")
        assert sum(n for _f, n in _names(tmp_path)) == 2

    def test_a_link_keeps_its_rows_while_the_real_file_cannot_be_loaded(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "real.csv", ["1,x", "2,y"])
        self._link(data_dir / "latest.csv", data_dir / "real.csv")
        assert _sync(tmp_path, data_dir, "latest.csv")["status"] == "success"
        (data_dir / "real.csv").write_bytes(b"id,name\n1,caf\xe9\n")

        result = _sync(tmp_path, data_dir)

        assert [f["file"] for f in result["failed_files"]] == ["real.csv"]
        assert _names(tmp_path) == [("latest.csv", 2)]

    def test_symlink_to_a_file_outside_the_folder_still_loads(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        outside = _csv(tmp_path / "elsewhere" / "latest_export.csv", ["1,x"])
        self._link(data_dir / "latest.csv", outside)

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        assert _names(tmp_path) == [("latest.csv", 1)]

    def test_broken_symlink_is_skipped(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        self._link(data_dir / "gone.csv", data_dir / "removed.csv")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert len(result["failed_files"]) >= 1
        assert _names(tmp_path) == [("a.csv", 1)]

    def test_symlink_loop_is_skipped(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        self._link(data_dir / "loop1.csv", data_dir / "loop2.csv")
        self._link(data_dir / "loop2.csv", data_dir / "loop1.csv")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert len(result["failed_files"]) >= 1
        assert _names(tmp_path) == [("a.csv", 1)]

    def test_loaded_file_whose_link_breaks_keeps_its_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        target = _csv(tmp_path / "elsewhere" / "export.csv", ["1,x", "2,y"])
        self._link(data_dir / "latest.csv", target)
        _csv(data_dir / "a.csv", ["3,z"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        target.unlink()

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["latest.csv"]
        assert _names(tmp_path) == [("a.csv", 1), ("latest.csv", 2)]


class TestPatterns:
    def test_directory_name_with_glob_characters(self, tmp_path: Path) -> None:
        folder = tmp_path / "Sales [Q1] 2026"
        folder.mkdir()
        _csv(folder / "a.csv", ["1,x"])

        result = _sync(tmp_path, folder)

        assert result["status"] == "success"
        assert _names(tmp_path) == [("a.csv", 1)]

    def test_double_star_reaches_every_level(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "root.csv", ["1,x"])
        _csv(data_dir / "one" / "first.csv", ["2,y"])
        _csv(data_dir / "one" / "two" / "second.csv", ["3,z"])

        result = _sync(tmp_path, data_dir, "**/*.csv")

        assert result["status"] == "success"
        assert [f for f, _n in _names(tmp_path)] == ["first.csv", "root.csv", "second.csv"]

    def test_single_level_patterns_still_work(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "a1.csv", ["1,x"])
        _csv(data_dir / "ab.csv", ["2,y"])
        _csv(data_dir / "sub" / "c.csv", ["3,z"])

        assert _sync(tmp_path, data_dir, "a?.csv")["status"] == "success"
        assert [f for f, _n in _names(tmp_path)] == ["a1.csv", "ab.csv"]


class TestEmptiedFile:
    def test_loaded_file_that_becomes_header_only_is_named_and_keeps_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x", "2,y"])
        _csv(data_dir / "b.csv", ["3,z"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        _csv(data_dir / "a.csv", [])
        os.utime(data_dir / "a.csv", (4_000_000_000, 4_000_000_000))

        first = _sync(tmp_path, data_dir)
        second = _sync(tmp_path, data_dir)

        for result in (first, second):
            assert result["status"] == "error"
            assert [f["file"] for f in result["failed_files"]] == ["a.csv"]
            assert "a.csv" in result["error"]
        assert _names(tmp_path) == [("a.csv", 2), ("b.csv", 1)]

    def test_emptied_file_beside_a_changed_file_is_still_reported(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        _csv(data_dir / "b.csv", ["2,y"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        _csv(data_dir / "a.csv", [])
        os.utime(data_dir / "a.csv", (4_000_000_000, 4_000_000_000))
        _csv(data_dir / "b.csv", ["2,y", "3,z"])
        os.utime(data_dir / "b.csv", (4_000_000_100, 4_000_000_100))

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["a.csv"]
        assert _names(tmp_path) == [("a.csv", 1), ("b.csv", 2)]

    def test_new_empty_file_is_still_not_a_failure(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        _csv(data_dir / "b.csv", [])

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        assert result["empty_files"] == ["b.csv"]
