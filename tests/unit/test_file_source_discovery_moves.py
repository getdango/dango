"""tests/unit/test_file_source_discovery_moves.py

Moved and re-loaded files, link graphs under `**`, and the watcher wiring (real DuckDB).
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.file_listing import list_source_files
from dango.platform.local.watcher import MultiTargetWatcher

pytestmark = pytest.mark.unit

SRC = "src"
SCHEMA = "raw_src"
LATER = 4_000_000_000


def _sync(tmp_path: Path, directory: Path, pattern: str = "**/*.csv") -> dict[str, Any]:
    db_path = tmp_path / "data" / "warehouse.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    config = CSVSourceConfig(directory=directory, file_pattern=pattern)
    return CSVLoader(tmp_path, db_path).load(SRC, config, SCHEMA)


def _query(tmp_path: Path, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(tmp_path / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _names(tmp_path: Path) -> list[tuple[str, int]]:
    return _query(
        tmp_path, f"SELECT _dango_filename, count(*) FROM {SCHEMA}.{SRC} GROUP BY 1 ORDER BY 1"
    )


def _csv(path: Path, rows: list[str], later: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(["id,name", *rows]) + "\n", encoding="utf-8")
    if later:
        os.utime(path, (LATER, LATER))
    return path


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    made = tmp_path / "csv_data"
    made.mkdir()
    return made


class TestMovedFileThatWasEdited:
    def test_a_file_edited_and_then_moved_loads_once(self, tmp_path: Path, data_dir: Path) -> None:
        _csv(data_dir / "inbox" / "s.csv", ["1,x", "2,y"])
        _csv(data_dir / "other.csv", ["9,o"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        _csv(data_dir / "inbox" / "s.csv", ["1,x", "2,y", "3,z"], later=True)
        assert _sync(tmp_path, data_dir)["status"] == "success"
        (data_dir / "archive").mkdir()
        os.rename(data_dir / "inbox" / "s.csv", data_dir / "archive" / "s.csv")

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        assert _names(tmp_path) == [("other.csv", 1), ("s.csv", 3)]

    def test_a_moved_file_edited_while_a_same_name_link_was_broken_keeps_one_copy(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "exports" / "dec" / "sales.csv", ["1,x", "2,y"])
        _csv(data_dir / "o.csv", ["9,o"])
        (data_dir / "current").mkdir()
        (data_dir / "current" / "sales.csv").symlink_to(data_dir / "exports" / "dec" / "sales.csv")
        assert _sync(tmp_path, data_dir)["status"] == "success"
        os.rename(data_dir / "exports" / "dec", data_dir / "exports" / "dec-old")

        broken = _sync(tmp_path, data_dir)

        assert broken["status"] == "partial"
        assert _names(tmp_path) == [("o.csv", 1), ("sales.csv", 2)]
        (data_dir / "current" / "sales.csv").unlink()
        assert _sync(tmp_path, data_dir)["status"] == "success"
        _csv(data_dir / "exports" / "dec-old" / "sales.csv", ["1,x", "2,y", "3,z"], later=True)
        assert _sync(tmp_path, data_dir)["status"] == "success"
        assert _sync(tmp_path, data_dir)["status"] == "success"
        assert _names(tmp_path) == [("o.csv", 1), ("sales.csv", 3)]


class TestReloadWithAnOldRecord:
    def test_an_edited_file_also_replaces_an_old_record_of_the_same_name_once(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "b" / "s.csv", ["1,x", "2,y"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        conn = duckdb.connect(str(tmp_path / "data" / "warehouse.duckdb"))
        try:
            # an older version's state: a gone file's record and its 2 rows under the same name
            conn.execute(
                "INSERT INTO _dango_file_metadata VALUES "
                "('src', ?, 10, TIMESTAMP '2020-01-01 00:00:00', 2, 'loaded', now(), NULL, NULL)",
                [str(data_dir / "gone" / "s.csv")],
            )
            conn.execute(f"INSERT INTO {SCHEMA}.src SELECT * FROM {SCHEMA}.src")
        finally:
            conn.close()
        _csv(data_dir / "b" / "s.csv", ["1,x", "2,y", "3,z"], later=True)

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "success"
        # 1.0.15: the old record is made one with the live record of its name (file identity,
        # amendment 1) and the edited file reloads; the old record is not counted as a deleted file
        assert (result["updated"], result["deleted"]) == (1, 0)
        assert _names(tmp_path) == [("s.csv", 3)]
        statuses = _query(tmp_path, "SELECT status FROM _dango_file_metadata ORDER BY file_path")
        assert sorted(statuses) == [("deleted",), ("updated",)]


class TestMoveTransaction:
    def test_a_failure_inside_the_move_transaction_keeps_old_rows_and_record(
        self, tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _csv(data_dir / "inbox" / "s.csv", ["1,x", "2,y"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        (data_dir / "archive").mkdir()
        os.rename(data_dir / "inbox" / "s.csv", data_dir / "archive" / "s.csv")
        monkeypatch.setattr(
            CSVLoader,
            "_build_insert_select",
            lambda self, conn, temp, target: ("INSERT INTO no_such_table SELECT 1", []),
        )

        result = _sync(tmp_path, data_dir)

        assert result["status"] == "error"
        assert _names(tmp_path) == [("s.csv", 2)]
        records = _query(
            tmp_path, "SELECT file_path, status FROM _dango_file_metadata ORDER BY file_path"
        )
        assert [(Path(p).parent.name, s) for p, s in records] == [("inbox", "loaded")]

    def test_a_moved_file_whose_new_copy_turns_unreadable_in_the_same_sync_keeps_its_rows(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "inbox" / "s.csv", ["1,x", "2,y"])
        _csv(data_dir / "other.csv", ["9,o"])
        assert _sync(tmp_path, data_dir)["status"] == "success"
        (data_dir / "archive").mkdir()
        os.rename(data_dir / "inbox" / "s.csv", data_dir / "archive" / "s.csv")
        (data_dir / "archive" / "s.csv").write_bytes(b"id,name\n1,caf\xe9\n")

        result = _sync(tmp_path, data_dir)

        assert [f["file"] for f in result["failed_files"]] == ["s.csv"]
        assert result["deleted"] == 0
        assert _names(tmp_path) == [("other.csv", 1), ("s.csv", 2)]


class TestBrokenLinkWording:
    def test_a_link_that_never_had_rows_is_not_said_to_have_kept_any(
        self, tmp_path: Path, data_dir: Path
    ) -> None:
        _csv(data_dir / "a.csv", ["1,x"])
        (data_dir / "gone.csv").symlink_to(data_dir / "missing.csv")

        result = _sync(tmp_path, data_dir)

        assert [f["file"] for f in result["failed_files"]] == ["gone.csv"]
        assert "earlier rows" not in result["failed_files"][0]["reason"]

    def test_a_link_that_had_rows_says_they_were_kept(self, tmp_path: Path, data_dir: Path) -> None:
        target = _csv(tmp_path / "elsewhere" / "t.csv", ["1,x"])
        (data_dir / "latest.csv").symlink_to(target)
        assert _sync(tmp_path, data_dir)["status"] == "success"
        target.unlink()

        result = _sync(tmp_path, data_dir)

        assert "earlier rows were kept" in result["failed_files"][0]["reason"]


class TestLinkGraphs:
    def test_a_branching_link_graph_is_walked_quickly(self, tmp_path: Path) -> None:
        folder = tmp_path / "data"
        level = folder
        for _ in range(14):
            nxt = level / "next"
            nxt.mkdir(parents=True)
            (level / "alt").symlink_to(nxt, target_is_directory=True)
            level = nxt
        _csv(level / "deep.csv", ["1,x"])
        found: list[Any] = []
        started = time.monotonic()
        worker = threading.Thread(
            target=lambda: found.append(list_source_files(folder, "**/*.csv", {".csv"})),
            daemon=True,
        )

        worker.start()
        worker.join(timeout=20)

        assert not worker.is_alive(), "listing did not finish"
        assert time.monotonic() - started < 5
        assert any(f.endswith("deep.csv") for f in found[0].files)

    def test_the_real_path_is_kept_over_a_path_through_a_folder_link(self, tmp_path: Path) -> None:
        folder = tmp_path / "data"
        _csv(folder / "real" / "x.csv", ["1,x"])
        (folder / "a_link").symlink_to(folder / "real", target_is_directory=True)

        listing = list_source_files(folder, "**/*.csv", {".csv"})

        assert [os.path.relpath(f, folder) for f in listing.files] == [
            os.path.join("real", "x.csv")
        ]


class TestWatcherWiring:
    def test_data_directories_of_a_project_under_a_dot_folder_are_watched(
        self, tmp_path: Path
    ) -> None:
        from dango.platform.local.watcher_runner import watch_data_directories

        project = tmp_path / ".work" / "project"
        data = project / "data"
        data.mkdir(parents=True)
        multi = MultiTargetWatcher()
        multi.add_watch_target(
            name="file_sync", callback=lambda event: None, watch_patterns={"*.csv"}
        )

        watch_data_directories(multi, project, ["data"])

        handler = multi.watchers["file_sync"].handler
        assert handler._should_process_file(str(data / "a.csv"))
        assert not handler._should_process_file(str(data / ".hidden" / "a.csv"))


class TestLinkGraphEdgeCases:
    def test_a_link_met_again_at_a_later_part_of_the_pattern_is_still_walked(
        self, tmp_path: Path
    ) -> None:
        folder = tmp_path / "data"
        _csv(folder / "b" / "y" / "x" / "f5_0.csv", ["1,x"])
        _csv(folder / "y" / "a" / "f4_0.csv", ["1,x"])
        (folder / "y" / "a" / "b").symlink_to(folder / "b" / "y" / "x", target_is_directory=True)

        listing = list_source_files(folder, "**/a/**/*.csv", {".csv"})

        rels = sorted(os.path.relpath(f, folder) for f in listing.files + list(listing.duplicates))
        assert os.path.join("y", "a", "b", "f5_0.csv") in rels
        assert os.path.join("y", "a", "f4_0.csv") in rels

    def test_a_link_to_another_drive_does_not_break_the_listing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        folder = tmp_path / "data"
        _csv(folder / "a.csv", ["1,x"])
        _csv(tmp_path / "elsewhere" / "t.csv", ["2,y"])
        (folder / "other_drive.csv").symlink_to(tmp_path / "elsewhere" / "t.csv")
        real_relpath = os.path.relpath

        def relpath(path: str, start: str = os.curdir) -> str:
            # what Windows does for paths on two drives
            if str(path).startswith(str(tmp_path / "elsewhere")):
                raise ValueError("path is on mount 'D:', start on mount 'C:'")
            return real_relpath(path, start)

        monkeypatch.setattr(os.path, "relpath", relpath)

        listing = list_source_files(folder, "*.csv", {".csv"})

        assert sorted(os.path.basename(f) for f in listing.files) == ["a.csv", "other_drive.csv"]

    def test_the_delete_guard_survives_a_link_to_another_drive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.web.source_file_guard import check_deletable_source_file

        folder = tmp_path / "data"
        _csv(folder / "a.csv", ["1,x"])
        _csv(tmp_path / "elsewhere" / "t.csv", ["2,y"])
        (folder / "other_drive.csv").symlink_to(tmp_path / "elsewhere" / "t.csv")
        real_relpath = os.path.relpath

        def relpath(path: str, start: str = os.curdir) -> str:
            if str(path).startswith(str(tmp_path / "elsewhere")):
                raise ValueError("path is on mount 'D:', start on mount 'C:'")
            return real_relpath(path, start)

        monkeypatch.setattr(os.path, "relpath", relpath)

        allowed = check_deletable_source_file(
            folder / "a.csv",
            source_dir=folder.resolve(),
            file_pattern="*.csv",
            project_root=tmp_path.resolve(),
            warehouse_path=(tmp_path / "data" / "warehouse.duckdb").resolve(),
        )

        assert allowed.path.name == "a.csv"
