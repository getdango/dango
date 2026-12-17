"""tests/unit/test_file_keys_fill_faults.py

The file-key fill (``dango/ingestion/file_keys.py``) when something goes wrong: a hard kill or
Ctrl+C before each of its statements, a warehouse error (disk full), two records with one key; its
key rules; a full refresh and a 1.0.14-style write after the fill (downgrade, then upgrade again).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion import csv_loader
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.file_keys import FILE_KEYS_ERROR_TYPE, below_setting, file_key
from tests.factories.file_keys import (
    SOURCE,
    TABLE,
    columns,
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
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    for rel, ids in {"a/x.csv": [1, 2], "b/y.csv": [3], "top.csv": [4]}.items():
        legacy_load(warehouse(root), put(root / "src", rel, ids, OLD))
    return root


def _unfilled(project: Path) -> bool:
    db = warehouse(project)
    keys = [r[1] for r in records(db)] if "file_key" in _record_columns(db) else []
    return "_dango_file_path" not in columns(db) and not any(keys)


def _filled(project: Path) -> bool:
    db = warehouse(project)
    return all(src == key for src, key in rows_by_src(db)) and [r[1] for r in records(db)] == [
        "a/x.csv",
        "b/y.csv",
        "top.csv",
    ]


def _record_columns(db: Path) -> list[str]:
    return [r[0] for r in query(db, "DESCRIBE _dango_file_metadata")]


class _Faulty:
    """A connection that fails before its *at*-th statement (counting from 1)."""

    def __init__(self, conn: Any, at: int, fault: BaseException | None) -> None:
        self.conn, self.at, self.fault, self.count = conn, at, fault, 0

    def _tick(self) -> None:
        self.count += 1
        if self.count == self.at and self.fault is not None:
            raise self.fault

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self._tick()
        return self.conn.execute(*args, **kwargs)

    def executemany(self, *args: Any, **kwargs: Any) -> Any:
        self._tick()
        return self.conn.executemany(*args, **kwargs)

    def close(self) -> None:
        self.conn.close()


def _with_fault(monkeypatch, at: int, fault: BaseException | None) -> list[_Faulty]:
    seen: list[_Faulty] = []
    real = csv_loader.fill_file_keys

    def wrapped(conn: Any, **kwargs: Any) -> Any:
        seen.append(_Faulty(conn, at, fault))
        return real(seen[-1], **kwargs)

    monkeypatch.setattr(csv_loader, "fill_file_keys", wrapped)
    return seen


def _saved(project: Path) -> Path:
    """A copy of the unfilled warehouse, put back by ``_restore()`` (same project folder)."""
    saved = project.parent / "unfilled.duckdb"
    shutil.copyfile(warehouse(project), saved)
    return saved


def _restore(project: Path, saved: Path) -> None:
    for leftover in warehouse(project).parent.glob("warehouse.duckdb*"):
        leftover.unlink()
    shutil.copyfile(saved, warehouse(project))


def _count_statements(project: Path, saved: Path, monkeypatch) -> int:
    probe = _with_fault(monkeypatch, 0, None)
    assert sync(project)["status"] == "success"
    assert _filled(project)
    _restore(project, saved)
    monkeypatch.undo()
    assert probe[0].count > 8
    return probe[0].count


def test_ctrl_c_before_any_statement_of_the_fill_changes_nothing(project: Path, monkeypatch):
    saved = _saved(project)
    total = _count_statements(project, saved, monkeypatch)
    for at in range(1, total + 1):
        _with_fault(monkeypatch, at, KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            sync(project)
        assert _unfilled(project), f"statement {at}"
    monkeypatch.undo()
    assert sync(project)["status"] == "success"
    assert _filled(project)


def test_a_warehouse_error_in_the_fill_refuses_with_its_type_only(project: Path, monkeypatch):
    saved = _saved(project)
    total = _count_statements(project, saved, monkeypatch)
    for at in range(2, total):  # every statement after BEGIN and before COMMIT
        _with_fault(monkeypatch, at, duckdb.IOException("No space left on device: quoted row 1,a"))
        result = sync(project)
        assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
        assert "IOException" in result["error"] and "quoted row" not in result["error"]
        assert _unfilled(project), f"statement {at}"
    monkeypatch.undo()
    assert sync(project)["status"] == "success"
    assert _filled(project)


_CHILD = """
import os, sys
from tests.factories.failure_injection import hard_kill
from pathlib import Path
from dango.ingestion import csv_loader
from tests.factories.file_keys import sync
at = int(sys.argv[2])
real = csv_loader.fill_file_keys
class Killing:
    def __init__(self, conn):
        self.conn, self.count = conn, 0
    def _tick(self):
        self.count += 1
        if self.count == at:
            hard_kill(9)
    def execute(self, *a, **k):
        self._tick()
        return self.conn.execute(*a, **k)
    def executemany(self, *a, **k):
        self._tick()
        return self.conn.executemany(*a, **k)
    def close(self):
        self.conn.close()
def wrapped(conn, **kwargs):
    killing = Killing(conn)
    result = real(killing, **kwargs)
    if at > killing.count:
        hard_kill(9)  # after COMMIT, before anything else
    return result
csv_loader.fill_file_keys = wrapped
sync(Path(sys.argv[1]))
hard_kill(0)
"""


def test_a_hard_kill_at_each_statement_leaves_all_or_nothing(project: Path, monkeypatch):
    saved = _saved(project)
    total = _count_statements(project, saved, monkeypatch)
    # UTF-8 stdio: on Windows the child's console is cp1252 and the loader's output would end it
    # before its first kill point
    env = {**os.environ, "PYTHONPATH": str(REPO), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    for at in range(1, total + 2):
        _restore(project, saved)
        done = subprocess.run(
            [sys.executable, "-c", _CHILD, str(project), str(at)], env=env, cwd=REPO, timeout=120
        )
        assert done.returncode == 9, f"statement {at}"
        if at <= total:  # killed before COMMIT ran: nothing of the fill is in the file
            assert _unfilled(project), f"statement {at}"
        else:
            assert _filled(project)
        again = sync(project)
        assert again["status"] == "success", again
        assert _filled(project), f"statement {at}"


def _second_record(project: Path, status: str) -> None:
    """A record somewhere else that already has key ``top.csv`` (a copied project's)."""
    db = warehouse(project)
    query(db, "ALTER TABLE _dango_file_metadata ADD COLUMN IF NOT EXISTS file_key VARCHAR")
    query(
        db,
        "INSERT INTO _dango_file_metadata (source_name, file_path, file_size, file_mtime, "
        "rows_loaded, status, loaded_at, file_key) VALUES (?, '/elsewhere/src/top.csv', 1, "
        "TIMESTAMP '2020-01-01', 1, ?, CURRENT_TIMESTAMP, 'top.csv')",
        [SOURCE, status],
    )
    if status != "deleted":
        query(db, f"INSERT INTO {TABLE} SELECT * FROM {TABLE} WHERE _dango_filename = 'top.csv'")


def test_a_deleted_record_sharing_a_key_is_dropped(project: Path) -> None:
    _second_record(project, "deleted")
    assert sync(project)["status"] == "success"
    assert _filled(project)


def test_two_live_records_with_one_key_are_refused(project: Path) -> None:
    _second_record(project, "loaded")
    result = sync(project)
    assert (result["status"], result["error_type"]) == ("error", FILE_KEYS_ERROR_TYPE)
    assert "(top.csv)" in result["error"]
    assert "_dango_file_path" not in columns(warehouse(project))


@pytest.mark.parametrize(
    ("path", "folder", "key"),
    [
        (os.path.join("/p", "src", "a", "x.csv"), os.path.join("/p", "src"), "a/x.csv"),
        (os.path.join("/p", "src", "x.csv"), os.path.join("/p", "src") + os.sep, "x.csv"),
        (os.path.join("/p", "srcs", "x.csv"), os.path.join("/p", "src"), None),
        (os.path.join("/q", "x.csv"), os.path.join("/p", "src"), None),
    ],
)
def test_a_files_key_is_its_path_below_the_folder(path: str, folder: str, key) -> None:
    assert file_key(path, folder) == (key or path)


@pytest.mark.parametrize(
    ("path", "setting", "key"),
    [
        ("/old/proj/src/a/x.csv", "src", "a/x.csv"),
        ("/old/proj/in/src/a/x.csv", "in/src", "a/x.csv"),
        ("/old/src/proj/src/a/x.csv", "src", None),  # twice: which one is unknown
        ("/old/proj/other/a/x.csv", "src", None),
        ("/old/proj/src/a/x.csv", "/abs/src", None),
        ("/old/proj/src", "src", None),
    ],
)
def test_a_moved_projects_record_is_placed_by_its_folder_setting(path, setting, key) -> None:
    assert below_setting(path, Path(setting)) == key


def test_a_full_refresh_of_an_unfilled_source_installs_keys(project: Path) -> None:
    runner = DltPipelineRunner(project)
    source = DataSource(
        name=SOURCE,
        type=SourceType.CSV,
        csv=CSVSourceConfig(directory=Path("src"), file_pattern="**/*.csv"),
    )
    result = runner._run_csv_source(source, full_refresh=True)
    assert result["status"] == "success", result
    assert _filled(project)
    assert sync(project)["skipped"] == 3


def test_a_downgraded_write_is_keyed_again(project: Path) -> None:
    """1.0.14 on a filled warehouse: a reload by name with NULL keys, a new file's record without
    a key. The next 1.0.15 sync keys both from the records."""
    assert sync(project)["status"] == "success"
    db = warehouse(project)
    put(project / "src", "a/x.csv", [1, 2, 9], OLD + 60)
    legacy_load(db, project / "src" / "a" / "x.csv", status="updated")
    legacy_load(db, put(project / "src", "c/new.csv", [7], OLD))
    assert query(db, f"SELECT COUNT(*) FROM {TABLE} WHERE _dango_file_path IS NULL") == [(4,)]

    result = sync(project)

    assert result["status"] == "success", result
    assert result["skipped"] == 4
    assert all(src == key for src, key in rows_by_src(db))
    assert [r[1] for r in records(db)] == ["a/x.csv", "b/y.csv", "c/new.csv", "top.csv"]
