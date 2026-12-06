"""tests/unit/test_possible_duplicates_verify.py

The check after a successful load: merge tables with no doubled rows leave the warning, others stay.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

pytestmark = pytest.mark.unit

NAME = "ev"
DS = "raw_ev"
RECORD = Path(".dango") / "state" / "possible_duplicates" / f"{NAME}.json"


@pytest.fixture
def con() -> Any:
    connection = duckdb.connect()
    connection.execute(f"CREATE SCHEMA {DS}")
    connection.execute(f"CREATE TABLE {DS}.once (_dlt_id VARCHAR, _dlt_load_id VARCHAR)")
    connection.execute(f"CREATE TABLE {DS}.twice (_dlt_id VARCHAR, _dlt_load_id VARCHAR)")
    connection.execute(f"INSERT INTO {DS}.once VALUES ('a', '1'), ('b', '1')")
    connection.execute(f"INSERT INTO {DS}.twice VALUES ('a', '1'), ('a', '1')")
    yield connection
    connection.close()


class _Unclosed:
    """The test's connection, kept open when the check closes it."""

    def __init__(self, con: Any) -> None:
        self._con = con

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def close(self) -> None:
        pass


def saved(project: Path) -> dict[str, Any] | None:
    path = project / RECORD
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def verify(project: Path, con: Any) -> None:
    from dango.ingestion.possible_duplicates import verify_after_load

    verify_after_load(project, NAME, lambda: _Unclosed(con))


def test_merge_table_without_doubled_rows_leaves_the_warning(tmp_path: Path, con: Any) -> None:
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"once": {"1"}, "twice": {"1"}}, verify={"once", "twice"})
    verify(tmp_path, con)

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"twice": ["1"]}
    assert after["verify"] == ["twice"]


def test_warning_with_no_table_left_is_removed(tmp_path: Path, con: Any) -> None:
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"once": {"1"}}, verify={"once"})
    verify(tmp_path, con)

    assert saved(tmp_path) is None


def test_append_tables_are_never_cleared(tmp_path: Path, con: Any) -> None:
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"once": {"1"}})
    verify(tmp_path, con)

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"once": ["1"]}


def test_table_that_cannot_be_checked_keeps_the_warning(tmp_path: Path, con: Any) -> None:
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"gone": {"1"}}, verify={"gone"})
    verify(tmp_path, con)

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"gone": ["1"]}


def test_warehouse_that_cannot_be_opened_keeps_the_warning(tmp_path: Path) -> None:
    from dango.ingestion.possible_duplicates import verify_after_load
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"once": {"1"}}, verify={"once"})

    def broken() -> Any:
        raise OSError("locked")

    verify_after_load(tmp_path, NAME, broken)
    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"once": ["1"]}


def test_table_once_saved_as_append_is_never_checked(tmp_path: Path) -> None:
    from dango.utils.possible_duplicates import read_warning, save_warning

    save_warning(tmp_path, NAME, DS, {"log": {"1"}})
    save_warning(tmp_path, NAME, DS, {"log": {"2"}, "events": {"2"}}, verify={"log", "events"})
    warning = read_warning(tmp_path, NAME)

    assert warning is not None and warning["verify"] == ["events"]


@pytest.mark.parametrize("value", ["events", [1]])
def test_bad_verify_list_counts_as_a_record_that_cannot_be_read(tmp_path: Path, value: Any) -> None:
    from dango.utils.possible_duplicates import read_warning

    path = tmp_path / RECORD
    path.parent.mkdir(parents=True)
    content = {"dataset": DS, "tables": {"events": ["1"]}, "verify": value}
    path.write_text(json.dumps(content), encoding="utf-8")
    warning = read_warning(tmp_path, NAME)

    assert warning is not None and warning["tables"] == {}
