"""tests/unit/test_file_keys_fill.py

The first 1.0.15 sync of a csv / local_files source made by an earlier version records which file
each row came from (``_dango_file_path``) and each record's key (``file_key``), proven from the
records in one transaction, or refuses with nothing changed (``dango/ingestion/file_keys.py``).
Every test runs the real loader on a real DuckDB file; the "earlier version" warehouse is written
the way 1.0.10-1.0.14 wrote it (``tests/factories/file_keys.py``).
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import pytest

from dango.ingestion.file_keys import FILE_KEYS_ERROR_TYPE, fill_needed
from dango.ingestion.file_records import DISAGREE_ERROR_TYPE
from tests.factories.file_keys import (
    SOURCE,
    TABLE,
    columns,
    data,
    has_record_key_column,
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


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    return root


def _db(project: Path) -> Path:
    return warehouse(project)


def _legacy(project: Path, files: dict[str, list[int]]) -> dict[str, Path]:
    paths = {rel: put(project / "src", rel, ids, OLD) for rel, ids in files.items()}
    for path in paths.values():
        legacy_load(_db(project), path)
    return paths


def _unchanged(project: Path) -> tuple:
    """Everything a refusal must leave as it was."""
    db = _db(project)
    return (
        columns(db),
        has_record_key_column(db),
        records(db)
        if has_record_key_column(db)
        else query(db, "SELECT * FROM _dango_file_metadata ORDER BY file_path"),
        data(db),
    )


def test_rows_of_an_earlier_version_get_their_file_without_a_reload(project: Path) -> None:
    _legacy(project, {"a/x.csv": [1, 2], "b/y.csv": [3], "top.csv": [4, 5, 6]})
    db = _db(project)
    before = data(db)

    result = sync(project)

    assert result["status"] == "success", result
    assert (result["new"], result["updated"], result["deleted"], result["skipped"]) == (0, 0, 0, 3)
    assert data(db) == before
    assert all(src == key for src, key in rows_by_src(db))
    assert [(r[1], r[2], r[3]) for r in records(db)] == [
        ("a/x.csv", "loaded", 2),
        ("b/y.csv", "loaded", 1),
        ("top.csv", "loaded", 3),
    ]
    assert columns(db)[-1] == "_dango_file_path"
    import duckdb

    conn = duckdb.connect(str(db))
    try:
        assert not fill_needed(conn, SOURCE, f"raw_{SOURCE}", SOURCE, True)
    finally:
        conn.close()


def test_new_and_reloaded_files_carry_their_key(project: Path) -> None:
    put(project / "src", "a/x.csv", [1, 2])
    assert sync(project)["status"] == "success"
    put(project / "src", "a/x.csv", [1, 2, 3], time.time() + 120)
    put(project / "src", "b/z.csv", [9])

    result = sync(project)

    assert (result["status"], result["new"], result["updated"]) == ("success", 1, 1)
    db = _db(project)
    assert rows_by_src(db) == [("a/x.csv", "a/x.csv")] * 3 + [("b/z.csv", "b/z.csv")]
    assert [(r[1], r[3]) for r in records(db)] == [("a/x.csv", 3), ("b/z.csv", 1)]


def test_names_with_quotes_spaces_and_other_letters_keep_their_key(project: Path) -> None:
    rel = "O'Brien & co #1/naïve file's.csv"
    _legacy(project, {rel: [1, 2]})
    assert sync(project)["status"] == "success"
    put(project / "src", "Zoë's/2.csv", [3])
    assert sync(project)["status"] == "success"
    assert rows_by_src(_db(project)) == [(rel, rel), (rel, rel), ("Zoë's/2.csv", "Zoë's/2.csv")]


def test_a_file_edited_then_moved_by_an_earlier_version_is_loaded_again(project: Path) -> None:
    """1.0.10-1.0.14: edit a file, move it to another folder: two live records, rows doubled."""
    db = _db(project)
    first = put(project / "src", "a/me.csv", [1, 2, 3], OLD)
    legacy_load(db, first)
    put(project / "src", "a/me.csv", [1, 2, 4], OLD + 60)
    legacy_load(db, first, status="updated")
    moved = project / "src" / "b" / "me.csv"
    moved.parent.mkdir()
    shutil.move(str(first), str(moved))
    put(project / "src", "b/me.csv", [1, 2, 4], OLD + 60)
    legacy_load(db, moved)  # the old move pairing only took status 'loaded': both stay live
    assert len(query(db, f"SELECT * FROM {TABLE}")) == 6

    result = sync(project)

    assert result["status"] == "success", result
    # the moved file is reloaded; its older record, made one with it, is no deleted file
    assert (result["new"], result["updated"], result["deleted"]) == (0, 1, 0)
    assert sorted(query(db, f"SELECT id, _dango_file_path FROM {TABLE}")) == [
        (1, "b/me.csv"),
        (2, "b/me.csv"),
        (4, "b/me.csv"),
    ]
    assert [(r[1], r[2], r[3]) for r in records(db) if r[2] != "deleted"] == [
        ("b/me.csv", "updated", 3)
    ]
    assert sync(project)["skipped"] == 1


def test_two_same_named_files_both_still_there_are_refused(project: Path) -> None:
    """Rows of two files of one name that both still exist cannot be told apart (R2)."""
    db = _db(project)
    for rel in ("a/x.csv", "b/x.csv"):
        legacy_load(db, put(project / "src", rel, [1], OLD))  # an older version loaded both
    put(project / "src", "c/other.csv", [5], OLD)
    before = _unchanged(project)

    result = sync(project, pattern="c/*.csv")  # neither is picked up now, both are still there

    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    assert "x.csv (a/x.csv, b/x.csv)" in result["error"]
    assert "--full-refresh" in result["error"]
    after = _unchanged(project)
    assert (after[0], after[3]) == (before[0], before[3])
    assert all(r[1] is None for r in records(db))


def test_two_same_named_files_still_there_in_a_copied_project_are_refused(
    project: Path, tmp_path: Path
) -> None:
    """The copy's records name the original's files; the copy's own files are what is there."""
    db = _db(project)
    for rel in ("a/x.csv", "b/x.csv"):
        legacy_load(db, put(project / "src", rel, [1], OLD))
    copy = tmp_path / "copy"
    shutil.copytree(project, copy, symlinks=True)
    before = _unchanged(copy)

    result = sync(copy, pattern="a/*.csv")  # a/x.csv is picked up, b/x.csv is still there

    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    assert "x.csv (a/x.csv, b/x.csv)" in result["error"]
    after = _unchanged(copy)
    assert (after[0], after[3]) == (before[0], before[3])


@pytest.mark.parametrize("name", ["_dango_file_path", "_DANGO_FILE_PATH"])
def test_a_column_of_the_users_with_the_key_name_is_never_overwritten(
    project: Path, name: str
) -> None:
    _legacy(project, {"a/x.csv": [1, 2]})
    db = _db(project)
    query(db, f'ALTER TABLE {TABLE} ADD COLUMN "{name}" VARCHAR')
    query(db, f"UPDATE {TABLE} SET \"{name}\" = 'mine-' || id")
    before = _unchanged(project)

    result = sync(project)

    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    assert "Rename it" in result["error"]
    assert query(db, f'SELECT "{name}" FROM {TABLE} ORDER BY id') == [("mine-1",), ("mine-2",)]
    after = _unchanged(project)
    assert (after[0], after[3]) == (before[0], before[3])
    assert all(r[1] is None for r in records(db))


def test_an_upper_case_key_column_holding_only_nulls_is_refused_and_its_rename_lets_edits_load(
    project: Path,
) -> None:
    """A user column ``_DANGO_FILE_PATH`` with no values: adopting it would leave a column the
    loader's schema checks (case-sensitive ``_dango_``) take for the user's, so every later reload
    would fail on it. It is refused like any user column, and the rename it names is the way out."""
    paths = _legacy(project, {"a/x.csv": [1, 2]})
    db = _db(project)
    query(db, f'ALTER TABLE {TABLE} ADD COLUMN "_DANGO_FILE_PATH" VARCHAR')
    before = _unchanged(project)

    result = sync(project)

    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    assert "Rename it" in result["error"]
    after = _unchanged(project)
    assert (after[0], after[3]) == (before[0], before[3])

    query(db, f'ALTER TABLE {TABLE} RENAME COLUMN "_DANGO_FILE_PATH" TO "_dango_file_path_kept"')
    assert sync(project)["status"] == "success"
    put(project / "src", "a/x.csv", [1, 2, 3])
    assert paths["a/x.csv"].exists()

    result = sync(project)

    assert result["status"] == "success", result
    assert sorted(query(db, f"SELECT id, _dango_file_path FROM {TABLE}")) == [
        (1, "a/x.csv"),
        (2, "a/x.csv"),
        (3, "a/x.csv"),
    ]


@pytest.mark.parametrize("name", ["_DANGO_FILE_PATH", "_DANGO_FİLE_PATH"])
def test_the_rename_advice_runs_as_written_for_the_column_as_spelled(
    project: Path, name: str
) -> None:
    """The advice renames the column as found: DuckDB's ``lower()`` folds the Turkish dotted
    capital I (U+0130) to ``i``, so the check finds that spelling, but its binder does not, so a
    statement naming the lower-case key would fail."""
    _legacy(project, {"a/x.csv": [1, 2]})
    db = _db(project)
    query(db, f'ALTER TABLE {TABLE} ADD COLUMN "{name}" VARCHAR')
    query(db, f"UPDATE {TABLE} SET \"{name}\" = 'mine-' || id")

    result = sync(project)

    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    advice = result["error"].split("(ALTER TABLE ", 1)[1].split(" on ", 1)[0]
    assert f'RENAME COLUMN "{name}" TO "_dango_file_path_kept"' in advice
    query(db, f"ALTER TABLE {advice}")
    assert query(db, f"SELECT _dango_file_path_kept FROM {TABLE} ORDER BY id") == [
        ("mine-1",),
        ("mine-2",),
    ]
    assert sync(project)["status"] == "success"


def test_the_rename_advice_names_the_warehouse_in_use(project: Path) -> None:
    """The refusal's ALTER TABLE advice names the warehouse the loader opened, not a default."""
    from dango.config.models import CSVSourceConfig
    from dango.ingestion.csv_loader import CSVLoader

    other = project / "elsewhere" / "wh.duckdb"
    other.parent.mkdir(parents=True)
    path = put(project / "src", "a/x.csv", [1, 2], OLD)
    legacy_load(other, path)
    query(other, f'ALTER TABLE {TABLE} ADD COLUMN "_dango_file_path" VARCHAR')
    query(other, f"UPDATE {TABLE} SET _dango_file_path = 'mine'")

    loader = CSVLoader(project, other)
    config = CSVSourceConfig(directory=Path("src"), file_pattern="**/*.csv")
    result = loader.load(SOURCE, config, target_schema=f"raw_{SOURCE}")

    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    assert str(other) in result["error"]
    assert "data/warehouse.duckdb" not in result["error"]


def test_a_view_in_place_of_the_table_is_refused_with_nothing_changed(project: Path) -> None:
    _legacy(project, {"a/x.csv": [1, 2]})
    db = _db(project)
    query(db, f'ALTER TABLE {TABLE} RENAME TO "kept"')
    query(db, f'CREATE VIEW {TABLE} AS SELECT * FROM "raw_s"."kept"')

    result = sync(project)

    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    assert "CatalogException" in result["error"] or "Exception" in result["error"]
    assert "_dango_file_path" not in [r[0] for r in query(db, 'DESCRIBE "raw_s"."kept"')]
    assert query(db, "SELECT table_type FROM information_schema.tables WHERE table_name = 's'") == [
        ("VIEW",)
    ]


def test_the_users_indexes_are_kept(project: Path) -> None:
    _legacy(project, {"a/x.csv": [1, 2], "b/y.csv": [3]})
    db = _db(project)
    query(db, f"CREATE INDEX my_src ON {TABLE} (src)")
    query(db, f"CREATE UNIQUE INDEX my_id ON {TABLE} (id)")

    assert sync(project)["status"] == "success"

    assert all(src == key for src, key in rows_by_src(db))
    names = {r[0] for r in query(db, "SELECT index_name FROM duckdb_indexes()")}
    assert {"my_src", "my_id"} <= names


def test_rows_deleted_by_hand_refuse_before_anything_is_added(project: Path) -> None:
    _legacy(project, {"a/x.csv": [1, 2], "b/y.csv": [3]})
    db = _db(project)
    query(db, f"DELETE FROM {TABLE} WHERE id = 2")
    before = columns(db)

    result = sync(project)

    assert (result["status"], result["error_type"]) == ("error", DISAGREE_ERROR_TYPE)
    assert "x.csv" in result["error"] and "--full-refresh" in result["error"]
    assert columns(db) == before


def test_rows_without_a_file_name_refuse(project: Path) -> None:
    """A dlt source loading into the file source's table (shared dataset): #891's refusal."""
    _legacy(project, {"a/x.csv": [1]})
    db = _db(project)
    query(db, f"INSERT INTO {TABLE} (id, src) VALUES (7, 'dlt')")

    result = sync(project)

    assert result["status"] == "error"
    assert "_dango_file_path" not in columns(db)


def test_a_gone_file_an_earlier_crash_half_deleted_is_keyed_then_removed(project: Path) -> None:
    """1.0.14 deleted a gone file's rows and marked its record in two statements."""
    paths = _legacy(project, {"a/x.csv": [1, 2], "b/y.csv": [3]})
    db = _db(project)
    paths["b/y.csv"].unlink()
    query(db, f"DELETE FROM {TABLE} WHERE _dango_filename = 'y.csv'")

    result = sync(project)

    assert result["status"] == "success", result
    assert rows_by_src(db) == [("a/x.csv", "a/x.csv")] * 2
    assert [(r[1], r[2]) for r in records(db)] == [("a/x.csv", "loaded"), ("b/y.csv", "deleted")]


def test_every_file_left_and_rows_kept_without_a_table_change(project: Path) -> None:
    """No file left: the fill keys the records; the empty-replace protection still refuses."""
    paths = _legacy(project, {"a/x.csv": [1]})
    paths["a/x.csv"].unlink()

    result = sync(project)

    assert result["status"] == "failed"
    assert rows_by_src(_db(project)) == [("a/x.csv", "a/x.csv")]
