"""tests/unit/test_file_keys_runtime.py

After the fill, a csv / local_files sync finds, reloads and deletes a file's rows by its key
(``_dango_file_path``): the path below the source folder, not the file name. Copying or moving the
project reloads nothing, a file's record follows the project, a case-only rename of a folder is
the same file, and changing the source folder never leaves rows without a record. Real loader,
real DuckDB file.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import duckdb
import pytest

from dango.ingestion.file_records import DISAGREE_ERROR_TYPE
from tests.factories.file_keys import (
    TABLE,
    legacy_load,
    link,
    put,
    query,
    records,
    rows_by_src,
    sync,
    warehouse,
)

pytestmark = pytest.mark.unit

OLD = time.time() - 3600


def _legacy(project: Path, files: dict[str, list[int]]) -> None:
    for rel, ids in files.items():
        legacy_load(warehouse(project), put(project / "src", rel, ids, OLD))


def _new_project(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    (root / "src").mkdir(parents=True)
    return root


def _rows_match_disk(project: Path, folder: str = "src") -> None:
    """Every row is a row of a file on disk, under that file's key, and nothing is missing."""
    base = project / folder
    expected = []
    for path in sorted(base.rglob("*.csv")):
        key = path.relative_to(base).as_posix()
        for line in path.read_text(encoding="utf-8").splitlines()[1:]:
            expected.append((int(line.split(",")[0]), key))
    got = sorted(query(warehouse(project), f"SELECT id, _dango_file_path FROM {TABLE}"))
    assert got == sorted(expected)


def _live(project: Path) -> list[tuple]:
    return [(r[1], r[3]) for r in records(warehouse(project)) if r[2] != "deleted"]


def test_a_copied_project_of_an_earlier_version_reloads_nothing(tmp_path: Path) -> None:
    """The records name the original project's files; the user's own column stays as it is."""
    original = _new_project(tmp_path)
    _legacy(original, {"a/x.csv": [1, 2], "b/y.csv": [3]})
    query(warehouse(original), f"ALTER TABLE {TABLE} ADD COLUMN note VARCHAR")
    query(warehouse(original), f"UPDATE {TABLE} SET note = 'hand ' || id")
    copy = tmp_path / "copy"
    shutil.copytree(original, copy, symlinks=True)
    original_bytes = warehouse(original).read_bytes()

    result = sync(copy)

    assert result["status"] == "success", result
    assert (result["new"], result["updated"], result["skipped"]) == (0, 0, 2)
    db = warehouse(copy)
    assert all(src == key for src, key in rows_by_src(db))
    assert query(db, f"SELECT note FROM {TABLE} ORDER BY id") == [
        ("hand 1",),
        ("hand 2",),
        ("hand 3",),
    ]
    assert warehouse(original).read_bytes() == original_bytes
    # the records now name the copy's files
    assert all(str(copy) in r[0] for r in records(db))
    assert sync(copy)["skipped"] == 2


def test_a_second_fill_keeps_record_keys_and_puts_every_row_right(tmp_path: Path) -> None:
    """After a downgrade (NULL keys) a copied project keeps its relative keys (seed 10197), and a
    row key that no longer matches its record is written again from the record."""
    original = _new_project(tmp_path)
    _legacy(original, {"a/x.csv": [1, 2], "b/y.csv": [3]})
    assert sync(original)["status"] == "success"
    copy = tmp_path / "copy"
    shutil.copytree(original, copy, symlinks=True)
    db = warehouse(copy)
    query(db, f"UPDATE {TABLE} SET _dango_file_path = NULL WHERE id = 1")
    query(db, f"UPDATE {TABLE} SET _dango_file_path = 'b/y.csv' WHERE id = 2")

    result = sync(copy)

    assert result["status"] == "success", result
    assert result["skipped"] == 2
    _rows_match_disk(copy)
    assert [r[1] for r in records(db)] == ["a/x.csv", "b/y.csv"]


def test_a_moved_filled_project_reloads_nothing(tmp_path: Path) -> None:
    original = _new_project(tmp_path)
    put(original / "src", "a/x.csv", [1, 2])
    put(original / "src", "y.csv", [3])
    assert sync(original)["status"] == "success"
    moved = tmp_path / "moved"
    shutil.move(str(original), str(moved))

    result = sync(moved)

    assert (result["status"], result["skipped"], result["new"]) == ("success", 2, 0)
    _rows_match_disk(moved)
    assert all(str(moved) in r[0] for r in records(warehouse(moved)))


class _FailingPathUpdate:
    """A connection whose update of a record's path fails (the rest goes to the real one)."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def execute(self, sql: str, *args):
        if sql.startswith("UPDATE _dango_file_metadata SET file_path"):
            raise duckdb.IOException("planted: disk full")
        return self._conn.execute(sql, *args)


def test_a_failed_follow_keeps_the_old_paths_and_the_next_sync_follows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dango.ingestion.csv_loader import CSVLoader

    original = _new_project(tmp_path)
    put(original / "src", "a/x.csv", [1, 2])
    put(original / "src", "y.csv", [3])
    assert sync(original)["status"] == "success"
    moved = tmp_path / "moved"
    shutil.move(str(original), str(moved))
    follow = CSVLoader._follow_moved_records
    with monkeypatch.context() as patch:
        patch.setattr(
            CSVLoader,
            "_follow_moved_records",
            lambda self, conn, record: follow(self, _FailingPathUpdate(conn), record),
        )
        result = sync(moved)

    assert (result["status"], result["skipped"], result["new"]) == ("success", 2, 0)
    _rows_match_disk(moved)
    assert all(str(original) in r[0] for r in records(warehouse(moved)))

    result = sync(moved)

    assert (result["status"], result["skipped"], result["new"]) == ("success", 2, 0)
    _rows_match_disk(moved)
    assert all(str(moved) in r[0] for r in records(warehouse(moved)))


def test_a_moved_project_whose_absolute_setting_follows_it_reloads_nothing(tmp_path: Path) -> None:
    """``directory`` is the absolute path of the project's own folder and is set to the new place
    after the move: the records name the old place, and their keys stay (no reload)."""
    original = _new_project(tmp_path)
    put(original / "src", "a/x.csv", [1, 2])
    put(original / "src", "y.csv", [3])
    assert sync(original, directory=original / "src")["status"] == "success"
    moved = tmp_path / "moved"
    shutil.move(str(original), str(moved))

    result = sync(moved, directory=moved / "src")

    assert (result["status"], result["skipped"], result["new"]) == ("success", 2, 0)
    _rows_match_disk(moved)
    assert all(str(moved) in r[0] for r in records(warehouse(moved)))


def test_a_key_that_no_longer_matches_its_record_refuses(tmp_path: Path) -> None:
    project = _new_project(tmp_path)
    put(project / "src", "a/x.csv", [1, 2])
    put(project / "src", "b/y.csv", [3])
    assert sync(project)["status"] == "success"
    query(warehouse(project), f"UPDATE {TABLE} SET _dango_file_path = 'b/y.csv' WHERE id = 2")
    before = query(warehouse(project), f"SELECT * FROM {TABLE} ORDER BY id")

    result = sync(project)

    assert (result["status"], result["error_type"]) == ("error", DISAGREE_ERROR_TYPE)
    assert "--full-refresh" in result["error"]
    assert query(warehouse(project), f"SELECT * FROM {TABLE} ORDER BY id") == before


def test_edits_moves_and_deletes_go_by_key(tmp_path: Path) -> None:
    project = _new_project(tmp_path)
    put(project / "src", "a/x.csv", [1, 2])
    put(project / "src", "b/y.csv", [3])
    put(project / "src", "c/z.csv", [4])
    assert sync(project)["status"] == "success"
    put(project / "src", "a/x.csv", [1, 2, 5], time.time() + 120)  # edited
    (project / "src" / "d").mkdir()
    shutil.move(str(project / "src" / "b" / "y.csv"), str(project / "src" / "d" / "y.csv"))
    (project / "src" / "c" / "z.csv").unlink()

    result = sync(project)

    assert result["status"] == "success", result
    assert (result["new"], result["updated"], result["deleted"]) == (1, 1, 2)
    _rows_match_disk(project)
    assert _live(project) == [("a/x.csv", 3), ("d/y.csv", 1)]


def test_a_moved_file_whose_new_copy_fails_keeps_its_rows(tmp_path: Path) -> None:
    project = _new_project(tmp_path)
    put(project / "src", "a/x.csv", [1, 2])
    assert sync(project)["status"] == "success"
    (project / "src" / "a" / "x.csv").unlink()
    broken = project / "src" / "b" / "x.csv"
    broken.parent.mkdir()
    broken.write_bytes(b"id,src\n" + bytes(range(1, 9)) + b",\x00\x01\n")

    result = sync(project)

    assert result["status"] in ("partial", "error"), result
    assert sorted(query(warehouse(project), f"SELECT id, _dango_file_path FROM {TABLE}")) == [
        (1, "a/x.csv"),
        (2, "a/x.csv"),
    ]
    assert _live(project) == [("a/x.csv", 2)]


def test_a_reload_takes_only_its_own_rows_when_a_same_named_file_keeps_its_rows(
    tmp_path: Path,
) -> None:
    """``b/c.csv`` became a broken link and keeps its earlier rows; in the moved project a new
    ``a/c.csv`` loads, then is edited and reloads: its old rows go by its key, never by the name
    the two share (a delete by name would take ``b/c.csv``'s kept rows too)."""
    original = _new_project(tmp_path)
    put(original / "src", "b/c.csv", [3])
    assert sync(original)["status"] == "success"
    (original / "src" / "b" / "c.csv").unlink()
    link(tmp_path / "nowhere.csv", original / "src" / "b" / "c.csv")
    sync(original)  # the broken link: its rows are kept
    project = tmp_path / "moved"
    shutil.move(str(original), str(project))
    put(project / "src", "a/c.csv", [1, 2])
    assert sync(project)["new"] == 1
    put(project / "src", "a/c.csv", [1, 2, 4], time.time() + 60)

    result = sync(project)

    assert result["updated"] == 1, result
    assert sorted(query(warehouse(project), f"SELECT id, _dango_file_path FROM {TABLE}")) == [
        (1, "a/c.csv"),
        (2, "a/c.csv"),
        (3, "b/c.csv"),
        (4, "a/c.csv"),
    ]
    assert sorted(_live(project)) == [("a/c.csv", 3), ("b/c.csv", 1)]


def test_a_new_source_folder_inside_the_old_one_never_leaves_rows_behind(tmp_path: Path) -> None:
    """``directory`` changed from ``src`` to ``src/sub``: the same file gets a new key (D3)."""
    project = _new_project(tmp_path)
    put(project / "src", "sub/x.csv", [1, 2])
    put(project / "src", "y.csv", [3])
    assert sync(project)["status"] == "success"

    result = sync(project, directory="src/sub")

    assert result["status"] == "success", result
    _rows_match_disk(project, "src/sub")
    assert _live(project) == [("x.csv", 2)]
    assert sync(project, directory="src/sub")["skipped"] == 1


@pytest.mark.parametrize("same_stamp", [False, True], ids=["other-file", "same-size-and-time"])
def test_a_new_source_folder_whose_keys_meet_old_keys_mixes_no_files(
    tmp_path: Path, same_stamp: bool
) -> None:
    """``src/x.csv`` had key ``x.csv``; with ``directory: src/sub``, ``src/sub/x.csv`` has it. The
    keys made under the old folder are made again first, so neither file takes the other's rows
    (``src/x.csv`` is then outside the folder: a gone file, its rows deleted by its own key)."""
    project = _new_project(tmp_path)
    outer, inner = project / "src" / "x.csv", project / "src" / "sub" / "x.csv"
    inner.parent.mkdir()
    outer.write_text("id,src\n1,out\n" + ("" if same_stamp else "2,out\n"), encoding="utf-8")
    inner.write_text("id,src\n3,inn\n", encoding="utf-8")
    for path in (outer, inner):
        os.utime(path, (OLD, OLD))
    assert outer.stat().st_size == inner.stat().st_size or not same_stamp
    assert sync(project, pattern="*.csv")["status"] == "success"
    assert sync(project, pattern="*.csv")["skipped"] == 1

    result = sync(project, directory="src/sub", pattern="*.csv")

    assert result["status"] == "success", result
    _rows_match_disk(project, "src/sub")
    assert _live(project) == [("x.csv", 1)]
    assert [r[0] for r in records(warehouse(project)) if r[2] != "deleted"] == [
        str(project / "src" / "sub" / "x.csv")
    ]
    again = sync(project, directory="src/sub", pattern="*.csv")
    assert (again["status"], again["skipped"]) == ("success", 1)
    _rows_match_disk(project, "src/sub")


@pytest.mark.parametrize("inside", [True, False], ids=["absolute-in-project", "absolute-outside"])
def test_an_absolute_source_folder_changed_to_its_subfolder_mixes_no_files(
    tmp_path: Path, inside: bool
) -> None:
    """The same as above with an absolute ``directory`` setting, in the project or outside it:
    ``sub/x.csv`` has the same size and time as the old ``x.csv`` but other rows. The old record
    is rebased (its path is its key now), so the new file loads instead of being taken as the old
    one unchanged."""
    project = _new_project(tmp_path)
    folder = (project / "data_in") if inside else (tmp_path / "outside")
    outer, inner = folder / "x.csv", folder / "sub" / "x.csv"
    inner.parent.mkdir(parents=True)
    outer.write_text("id,src\n1,out\n", encoding="utf-8")
    inner.write_text("id,src\n3,inn\n", encoding="utf-8")
    for path in (outer, inner):
        os.utime(path, (OLD, OLD))
    assert outer.stat().st_size == inner.stat().st_size
    assert sync(project, directory=folder, pattern="*.csv")["status"] == "success"

    result = sync(project, directory=folder / "sub", pattern="*.csv")

    assert result["status"] == "success", result
    _rows_match_disk(project, str(folder / "sub"))
    assert _live(project) == [("x.csv", 1)]
    assert [r[0] for r in records(warehouse(project)) if r[2] != "deleted"] == [str(inner)]
    again = sync(project, directory=folder / "sub", pattern="*.csv")
    assert (again["status"], again["skipped"]) == ("success", 1)


def _abs(path: str) -> str:
    return os.path.abspath(path)  # a drive on Windows


@pytest.mark.parametrize(
    ("path", "key", "folder", "setting", "copy"),
    [
        ("/old/proj/src/a/x.csv", "a/x.csv", "/new/proj/src", "src", True),
        ("/old/proj/src/x.csv", "x.csv", "/new/proj/src/sub", "src/sub", False),
        ("/old/shared/x.csv", "x.csv", "/new/shared", "../shared", True),
        ("/old/proj/src/x.csv", "/old/proj/src/x.csv", "/new/proj/src", "src", False),
        ("/old/proj/src/x.csv", "x.csv", "/new/proj/src", None, True),
        ("/abs/outside/x.csv", "x.csv", "/abs/outside/sub", None, False),
        ("/abs/outside/sub/x.csv", "x.csv", "/abs/outside", None, False),
        ("/abs/outside/sub/x.csv", "sub/x.csv", "/abs/outside/sub", None, False),
    ],
    ids=[
        "relative-copy",
        "relative-subfolder",
        "beside-the-project",
        "path-as-key",
        "absolute-moved-with-the-project",
        "absolute-to-subfolder",
        "absolute-to-parent",
        "absolute-below-the-folder",
    ],
)
def test_a_record_outside_the_project_keeps_its_key_only_as_a_copys(
    path: str, key: str, folder: str, setting: str | None, copy: bool
) -> None:
    from dango.ingestion.file_key_rebase import _names_a_copy

    if key.startswith("/"):
        key = _abs(key)
    chosen = Path(setting) if setting else Path(_abs(folder))
    assert _names_a_copy(_abs(path), key, _abs(folder), chosen) is copy


def test_the_file_classification_is_printed_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sync that fills and rebases classifies the files again; the user sees one count."""
    project = _new_project(tmp_path)
    _legacy(project, {"sub/x.csv": [1, 2], "y.csv": [3]})
    capsys.readouterr()

    result = sync(project, directory="src/sub")

    assert result["status"] == "success", result
    out = capsys.readouterr().out
    assert out.count("File classification") == 1, out
    assert out.count("New: ") == 1, out


def _case_insensitive(folder: Path) -> bool:
    probe = folder / "CaseProbe"
    probe.write_text("x", encoding="utf-8")
    try:
        return (folder / "caseprobe").exists()
    finally:
        probe.unlink()


def test_a_case_only_rename_of_a_folder_is_the_same_file(tmp_path: Path) -> None:
    """macOS / Windows: ``Q1/x.csv`` -> ``q1/x.csv`` still exists under its old spelling."""
    project = _new_project(tmp_path)
    if not _case_insensitive(project / "src"):
        pytest.skip("the volume tells letter case apart: the old spelling is gone")
    put(project / "src", "Q1/x.csv", [1, 2])
    put(project / "src", "Case.csv", [3])
    assert sync(project)["status"] == "success"
    os.rename(project / "src" / "Q1", project / "src" / "tmp")
    os.rename(project / "src" / "tmp", project / "src" / "q1")
    os.rename(project / "src" / "Case.csv", project / "src" / "case.csv")

    result = sync(project)

    assert result["status"] == "success", result
    assert sorted(query(warehouse(project), f"SELECT id, _dango_file_path FROM {TABLE}")) == [
        (1, "q1/x.csv"),
        (2, "q1/x.csv"),
        (3, "case.csv"),
    ]
    assert _live(project) == [("case.csv", 1), ("q1/x.csv", 2)]


def test_every_file_gone_is_still_protected(tmp_path: Path) -> None:
    project = _new_project(tmp_path)
    put(project / "src", "a/x.csv", [1, 2])
    assert sync(project)["status"] == "success"
    (project / "src" / "a" / "x.csv").unlink()

    result = sync(project)

    assert result["status"] == "failed"
    assert len(query(warehouse(project), f"SELECT * FROM {TABLE}")) == 2
