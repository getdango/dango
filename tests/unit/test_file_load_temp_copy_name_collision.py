"""tests/unit/test_file_load_temp_copy_name_collision.py

A file load's clean-up drops only its own temp copy, never a warehouse table of the same name.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion.csv_loader import CSVLoader
from tests.factories.file_load_leftovers import NAME, SCHEMA, make_project
from tests.factories.file_load_leftovers import sql as _sql
from tests.factories.file_load_leftovers import sync as _sync
from tests.factories.file_load_leftovers import warehouse as _db

pytestmark = pytest.mark.unit

SECOND = 1_700_000_000  # every temp copy of the load is named after this second
USER_ROWS = [("keep me",), ("and me",)]


class _FixedClock(datetime):
    """`datetime` whose now() is SECOND, so the loader's temp copy name is known."""

    @classmethod
    def now(cls, tz: Any = None) -> _FixedClock:  # type: ignore[override]
        return cls.fromtimestamp(SECOND, tz)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return make_project(tmp_path)


def _user_table(root: Path, name: str) -> None:
    """The user's own table in main, named exactly like the load's temp copy."""
    _db(root).parent.mkdir(parents=True, exist_ok=True)
    _sql(root, f'CREATE TABLE main."{name}" (note VARCHAR)')
    _sql(root, f"INSERT INTO main.\"{name}\" VALUES ('keep me'), ('and me')")


def _user_rows(root: Path, name: str) -> list[tuple]:
    return _sql(root, f'SELECT note FROM main."{name}" ORDER BY note DESC')


def _read_fails(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The file read (the temp copy's create step) fails, so no temp copy exists."""
    calls: list[str] = []

    def failing_read(self: CSVLoader, conn: Any, temp_table: str, *args: Any, **kw: Any) -> None:
        calls.append(temp_table)
        raise duckdb.ConversionException("Could not convert string 'x' to INT64")

    monkeypatch.setattr(CSVLoader, "_create_temp_table", failing_read)
    return calls


def _sync_quietly(root: Path) -> dict | None:
    try:
        return _sync(root)
    except Exception:
        return None


def test_a_failed_first_read_keeps_a_same_named_user_table(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = f"_temp_schema_{SECOND}"
    _user_table(root, name)
    monkeypatch.setattr("dango.ingestion.csv_loader.datetime", _FixedClock)
    calls = _read_fails(monkeypatch)

    _sync_quietly(root)

    assert calls and calls[0] == f'"{name}"'  # the collision really happened
    assert _user_rows(root, name) == USER_ROWS


def test_a_failed_read_of_a_new_file_keeps_a_same_named_user_table(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _sync(root)["status"] == "success"
    (root / "uploads" / "c.csv").write_text("id,item\n4,d\n", encoding="utf-8")
    name = f"_temp_{NAME}_{SECOND}"
    _user_table(root, name)
    monkeypatch.setattr("dango.ingestion.csv_loader.datetime", _FixedClock)
    calls = _read_fails(monkeypatch)

    _sync_quietly(root)

    assert calls == [f'"{name}"']
    assert _user_rows(root, name) == USER_ROWS


def test_a_failed_read_of_an_updated_file_keeps_a_same_named_user_table(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _sync(root)["status"] == "success"
    (root / "uploads" / "a.csv").write_text("id,item\n1,a\n2,b\n5,e\n", encoding="utf-8")
    name = f"_temp_{NAME}_{SECOND}"
    _user_table(root, name)
    monkeypatch.setattr("dango.ingestion.csv_loader.datetime", _FixedClock)
    calls = _read_fails(monkeypatch)

    _sync_quietly(root)

    assert calls == [f'"{name}"']
    assert _user_rows(root, name) == USER_ROWS


def test_a_failure_after_the_copy_is_made_keeps_a_same_named_user_table(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _sync(root)["status"] == "success"
    (root / "uploads" / "c.csv").write_text("id,item\n4,d\n", encoding="utf-8")
    name = f"_temp_{NAME}_{SECOND}"
    _user_table(root, name)
    monkeypatch.setattr("dango.ingestion.csv_loader.datetime", _FixedClock)
    calls: list[str] = []

    def failing_insert(self: CSVLoader, conn: Any, temp_table: str, target: str) -> Any:
        calls.append(temp_table)  # the temp copy exists now
        raise duckdb.IOException("disk full")

    monkeypatch.setattr(CSVLoader, "_build_insert_select", failing_insert)

    _sync_quietly(root)

    assert calls == [f'"{name}"']
    assert _user_rows(root, name) == USER_ROWS


def test_a_successful_load_never_touches_a_same_named_user_table(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (f"_temp_schema_{SECOND}", f"_temp_{NAME}_{SECOND}"):
        _user_table(root, name)
    monkeypatch.setattr("dango.ingestion.csv_loader.datetime", _FixedClock)

    assert _sync(root)["status"] == "success"  # a new table, then each file
    (root / "uploads" / "a.csv").write_text("id,item\n1,a\n2,b\n5,e\n", encoding="utf-8")
    (root / "uploads" / "c.csv").write_text("id,item\n4,d\n", encoding="utf-8")
    assert _sync(root)["status"] == "success"  # an updated file and a new file

    for name in (f"_temp_schema_{SECOND}", f"_temp_{NAME}_{SECOND}"):
        assert _user_rows(root, name) == USER_ROWS
    loaded = _sql(root, f"SELECT id, item FROM {SCHEMA}.{NAME} ORDER BY id")
    assert loaded == [(1, "a"), (2, "b"), (3, "c"), (4, "d"), (5, "e")]
