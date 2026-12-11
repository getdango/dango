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

import pytest

from dango.ingestion.file_records import DISAGREE_ERROR_TYPE
from tests.factories.file_keys import (
    TABLE,
    legacy_load,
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
