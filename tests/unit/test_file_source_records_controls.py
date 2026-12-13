"""tests/unit/test_file_source_records_controls.py

Controls for the check of rows against file records (WP-168): every state a sync of this version
(or an earlier one) leaves on its own must never be refused as "rows do not match the records".
Each case drives real syncs and, after every plain sync, checks that it was not refused that way
and that the table holds exactly the rows of the files the source picks up.
"""

from __future__ import annotations

import json
import os
import shutil
from collections import Counter
from functools import partial
from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.orphan_drop import drop_orphans
from tests.factories.failure_injection import EXCEPTION, INTERRUPT, Injector, run_injected
from tests.factories.partial_file_source import NAME, SCHEMA, bump_mtime, run_method, write_good

pytestmark = pytest.mark.unit

TABLE = f"{SCHEMA}.{NAME}"


@pytest.fixture(params=["csv", "local_files"])
def kind(request) -> str:
    return request.param


@pytest.fixture
def src_dir(tmp_path: Path) -> Path:
    d = tmp_path / "src"
    d.mkdir()
    return d


@pytest.fixture
def runner(tmp_path: Path) -> DltPipelineRunner:
    return DltPipelineRunner(tmp_path)


def _source(kind: str, directory: Path, pattern: str = "**/*.csv") -> DataSource:
    if kind == "csv":
        return DataSource(
            name=NAME,
            type=SourceType.CSV,
            csv=CSVSourceConfig(directory=directory, file_pattern=pattern),
        )
    files = LocalFilesSourceConfig(directory=directory, file_pattern=pattern)
    return DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=files)


def _put(root: Path, relative: str, rows: list[str]) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    return write_good(path, rows)


def _query(runner: DltPipelineRunner, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(runner.duckdb_path), config={"access_mode": "read_only"})
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _write_db(runner: DltPipelineRunner, sql: str) -> None:
    conn = duckdb.connect(str(runner.duckdb_path))
    try:
        conn.execute(sql)
    finally:
        conn.close()


def _table_rows(runner: DltPipelineRunner) -> Counter:
    return Counter(_query(runner, f"SELECT id, _dango_filename FROM {TABLE}"))


def _disk_rows(root: Path, names: list[str]) -> Counter:
    """(id, file name) of every data line of *names* (CSV files written by ``_put``)."""
    found: Counter = Counter()
    for relative in names:
        lines = (root / relative).read_text(encoding="utf-8").splitlines()[1:]
        found.update((int(line.split(",")[0]), os.path.basename(relative)) for line in lines)
    return found


def _not_refused(result: dict) -> None:
    assert result.get("error_type") != "file_records_disagree", result.get("error")
    assert "do not match the files recorded" not in (result.get("error") or "")


def _sync_ok(
    runner: DltPipelineRunner, src: DataSource, root: Path, files: list[str], **kw
) -> dict:
    """A plain sync that is a success and leaves exactly the rows of *files*."""
    result = run_method(runner, src, **kw)
    _not_refused(result)
    assert result["status"] == "success", result.get("error")
    assert _table_rows(runner) == _disk_rows(root, files)
    return result


def test_moves_renames_replacements_and_restores(kind, src_dir, runner, tmp_path) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "in/a.csv", ["1,a", "2,a"])
    _put(src_dir, "b.csv", ["3,b"])
    _sync_ok(runner, src, src_dir, ["in/a.csv", "b.csv"])
    (src_dir / "out").mkdir()
    os.rename(src_dir / "in" / "a.csv", src_dir / "out" / "a.csv")  # same name, other folder
    _sync_ok(runner, src, src_dir, ["out/a.csv", "b.csv"])
    os.rename(src_dir / "out" / "a.csv", src_dir / "out" / "c.csv")  # another name
    _sync_ok(runner, src, src_dir, ["out/c.csv", "b.csv"])
    backup = tmp_path / "b_backup.csv"
    shutil.copy2(src_dir / "b.csv", backup)
    b = _put(src_dir, "b.csv", ["3,b", "4,b", "4,b"])  # duplicate rows inside a file
    bump_mtime(b)
    _sync_ok(runner, src, src_dir, ["out/c.csv", "b.csv"])
    (src_dir / "b.csv").unlink()
    _put(src_dir, "in/b.csv", ["5,b"])  # replaced by a same-named file elsewhere
    _sync_ok(runner, src, src_dir, ["out/c.csv", "in/b.csv"])
    (src_dir / "in" / "b.csv").unlink()
    shutil.copy2(backup, src_dir / "b.csv")  # restored with its old size and time
    _sync_ok(runner, src, src_dir, ["out/c.csv", "b.csv"])
    os.rename(src_dir / "b.csv", src_dir / "B.csv")  # a letter-case rename
    _sync_ok(runner, src, src_dir, ["out/c.csv", "B.csv"])


def test_empty_failed_and_left_out_files(kind, src_dir, runner, tmp_path) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a"])
    b = _put(src_dir, "b.csv", ["2,b"])
    (src_dir / "h.csv").write_text("id,item\n", encoding="utf-8")
    (src_dir / "z.csv").write_bytes(b"")
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv"])
    good = b.read_bytes()
    b.write_text("id,item\n", encoding="utf-8")  # emptied: its earlier rows are kept
    bump_mtime(b)
    kept = run_method(runner, src)
    _not_refused(kept)
    assert kept["status"] in ("partial", "error")
    assert _table_rows(runner) == _disk_rows(src_dir, ["a.csv"]) + Counter({(2, "b.csv"): 1})
    b.write_bytes(b"id,item\n\xff\xfe,\x00\n")  # unreadable: it fails, rows kept
    bump_mtime(b, 240)
    _not_refused(run_method(runner, src))
    b.write_bytes(good)
    bump_mtime(b, 360)
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv"])
    target = _put(tmp_path, "t.csv", ["7,l"])
    (src_dir / "l.csv").symlink_to(target)  # a link loads; broken later it keeps its rows
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv", "l.csv"])
    target.unlink()
    _not_refused(run_method(runner, src))
    _put(tmp_path, "t.csv", ["7,l", "8,l"])
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv", "l.csv"])
    (src_dir / "l.csv").unlink()
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv"])


def test_same_named_files_are_refused_as_duplicates_not_as_records(kind, src_dir, runner) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "one/a.csv", ["1,a"])
    _sync_ok(runner, src, src_dir, ["one/a.csv"])
    _put(src_dir, "two/a.csv", ["2,a"])
    refused = run_method(runner, src)
    _not_refused(refused)
    assert refused["error_type"] == "duplicate_filenames"
    (src_dir / "one" / "a.csv").unlink()
    _sync_ok(runner, src, src_dir, ["two/a.csv"])


def test_schema_changes_json_and_parquet(src_dir, runner) -> None:
    src = DataSource(
        name=NAME,
        type=SourceType.LOCAL_FILES,
        local_files=LocalFilesSourceConfig(directory=src_dir, file_pattern="*.*"),
    )
    (src_dir / "a.json").write_text(json.dumps([{"id": 1, "item": "j"}, {"id": 2, "item": "j"}]))
    (src_dir / "b.jsonl").write_text('{"id": 3, "item": "l"}\n')
    conn = duckdb.connect()
    conn.execute(
        f"COPY (SELECT 4 AS id, 'p' AS item) TO '{src_dir / 'c.parquet'}' (FORMAT PARQUET)"
    )
    conn.close()
    assert run_method(runner, src)["status"] == "success"
    (src_dir / "d.csv").write_text("id,item,extra\n5,c,x\n", encoding="utf-8")
    runner.allow_schema_changes = True
    evolved = run_method(runner, src)
    _not_refused(evolved)
    assert evolved["status"] == "success", evolved.get("error")
    (src_dir / "b.jsonl").unlink()  # a file without the added column needs the flag again
    (src_dir / "a.json").write_text(json.dumps([{"id": 1, "item": "j"}]))
    bump_mtime(src_dir / "a.json")
    after = run_method(runner, src)
    _not_refused(after)
    assert after["status"] == "success", after.get("error")
    names = Counter(n for (n,) in _query(runner, f"SELECT _dango_filename FROM {TABLE}"))
    assert names == {"a.json": 1, "c.parquet": 1, "d.csv": 1}


def test_full_refreshes_and_a_kept_older_backup_copy(kind, src_dir, runner) -> None:
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a"])
    _sync_ok(runner, src, src_dir, ["a.csv"])
    _write_db(runner, f"CREATE TABLE {SCHEMA}.{NAME}_pre_refresh_backup AS SELECT * FROM {TABLE}")
    _put(src_dir, "b.csv", ["2,b"])
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv"])
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv"], full_refresh=True)
    (src_dir / "a.csv").unlink()
    _sync_ok(runner, src, src_dir, ["b.csv"])
    _sync_ok(runner, src, src_dir, ["b.csv"], full_refresh=True, allow_empty_replace=True)
    (src_dir / "b.csv").unlink()
    emptied = run_method(runner, src, allow_empty_replace=True)
    _not_refused(emptied)
    assert _table_rows(runner) == Counter()
    _put(src_dir, "c.csv", ["3,c"])
    _sync_ok(runner, src, src_dir, ["c.csv"])


def test_no_file_left_and_no_table_retires_the_records(kind, src_dir, runner) -> None:
    """Every file removed and the table dropped: there is no row anywhere and nothing to load, so
    the records are retired (not a missing-table refusal) and a new file loads by itself."""
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a"])
    _sync_ok(runner, src, src_dir, ["a.csv"])
    _write_db(runner, f"DROP TABLE {TABLE}")
    (src_dir / "a.csv").unlink()

    result = run_method(runner, src)

    _not_refused(result)
    assert "does not exist" not in (result.get("error") or "")
    statuses = {s for (s,) in _query(runner, "SELECT status FROM _dango_file_metadata")}
    assert statuses == {"deleted"}
    _put(src_dir, "b.csv", ["2,b"])
    _sync_ok(runner, src, src_dir, ["b.csv"])


def test_db_clean_restore_and_a_moved_project(kind, tmp_path, runner) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    src = _source(kind, src_dir)
    _put(src_dir, "a.csv", ["1,a"])
    _sync_ok(runner, src, src_dir, ["a.csv"])
    # what `dango db clean` does for the source once it is removed from sources.yml
    assert not drop_orphans(
        runner.duckdb_path, [(SCHEMA, NAME, "0")], set(), project_root=tmp_path
    ).failed
    _sync_ok(runner, src, src_dir, ["a.csv"])  # added back: loads again
    saved = tmp_path / "saved.duckdb"
    shutil.copy2(runner.duckdb_path, saved)
    a = _put(src_dir, "a.csv", ["1,a", "2,a"])
    bump_mtime(a)
    _put(src_dir, "b.csv", ["3,b"])
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv"])
    shutil.copy2(saved, runner.duckdb_path)  # the warehouse restored from a backup
    _sync_ok(runner, src, src_dir, ["a.csv", "b.csv"])
    moved = tmp_path / "moved"
    shutil.move(src_dir, moved)  # the project's folder moved: every path changes
    _sync_ok(runner, _source(kind, moved), moved, ["a.csv", "b.csv"])


def test_two_records_of_one_name_left_by_an_older_version(kind, src_dir, runner) -> None:
    """Two loaded records of one name with both files' rows: repaired, not refused."""
    src = _source(kind, src_dir)
    _put(src_dir, "b/x.csv", ["1,x", "2,x"])
    _sync_ok(runner, src, src_dir, ["b/x.csv"])
    _write_db(runner, f"INSERT INTO {TABLE} SELECT * FROM {TABLE}")
    _write_db(
        runner,
        "INSERT INTO _dango_file_metadata (source_name, file_path, file_size, file_mtime, "
        "rows_loaded, status, loaded_at, error_message) SELECT source_name, "
        f"replace(file_path, '{os.sep}b{os.sep}', '{os.sep}gone{os.sep}'), "
        "file_size, file_mtime, rows_loaded, status, loaded_at, error_message "
        "FROM _dango_file_metadata",
    )
    _sync_ok(runner, src, src_dir, ["b/x.csv"])
    _sync_ok(runner, src, src_dir, ["b/x.csv"])


def _scenario(kind: str, root: Path) -> tuple[DltPipelineRunner, DataSource]:
    src_dir = root / "src"
    _put(src_dir, "in/a.csv", ["1,a"])
    _put(src_dir, "b.csv", ["2,b"])
    _put(src_dir, "c.csv", ["3,c"])
    runner = DltPipelineRunner(root)
    src = _source(kind, src_dir)
    assert run_method(runner, src)["status"] == "success"
    (src_dir / "out").mkdir()
    os.rename(src_dir / "in" / "a.csv", src_dir / "out" / "a.csv")
    bump_mtime(_put(src_dir, "b.csv", ["2,b", "4,b"]))
    (src_dir / "c.csv").unlink()
    _put(src_dir, "d.csv", ["5,d"])
    return runner, src


@pytest.mark.parametrize("mode", [EXCEPTION, INTERRUPT])
def test_a_sync_stopped_at_any_write_is_never_refused_next_time(
    kind, mode, tmp_path_factory
) -> None:
    recorder = Injector()
    runner, src = _scenario(kind, tmp_path_factory.mktemp("rec"))
    run_injected(recorder, partial(run_method, runner, src))
    keys = list(dict.fromkeys((p.key, p.occurrence) for p in recorder.points))
    assert len(keys) > 10
    for key in keys:
        root = tmp_path_factory.mktemp("pt")
        runner, src = _scenario(kind, root)
        run_injected(Injector(mode=mode, target=key), partial(run_method, runner, src))
        files = ["out/a.csv", "b.csv", "d.csv"]
        _sync_ok(runner, src, root / "src", files)
