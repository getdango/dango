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


def test_table_saved_again_as_append_is_no_longer_checked(tmp_path: Path) -> None:
    from dango.utils.possible_duplicates import read_warning, save_warning

    save_warning(tmp_path, NAME, DS, {"events": {"1"}}, verify={"events"})
    save_warning(tmp_path, NAME, DS, {"events": {"2"}})
    warning = read_warning(tmp_path, NAME)

    assert warning is not None and warning["verify"] == []


@pytest.mark.parametrize("value", ["events", [1]])
def test_bad_verify_list_counts_as_a_record_that_cannot_be_read(tmp_path: Path, value: Any) -> None:
    from dango.utils.possible_duplicates import read_warning

    path = tmp_path / RECORD
    path.parent.mkdir(parents=True)
    content = {"dataset": DS, "tables": {"events": ["1"]}, "verify": value}
    path.write_text(json.dumps(content), encoding="utf-8")
    warning = read_warning(tmp_path, NAME)

    assert warning is not None and warning["tables"] == {}


def test_remove_tables_leaves_append_tables(tmp_path: Path) -> None:
    from dango.utils.possible_duplicates import remove_tables, save_warning

    save_warning(tmp_path, NAME, DS, {"log": {"1"}})
    save_warning(tmp_path, NAME, DS, {"events": {"1"}}, verify={"events"})
    remove_tables(tmp_path, NAME, {"log", "events"})

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"log": ["1"]} and after["verify"] == []


STAGING = "raw_ev_staging"


@pytest.fixture
def staging(con: Any) -> Any:
    con.execute(f"CREATE SCHEMA {STAGING}")
    con.execute(f"CREATE TABLE {STAGING}.log (_dlt_id VARCHAR, _dlt_load_id VARCHAR)")
    con.execute(f"CREATE TABLE {STAGING}.log__tags (_dlt_id VARCHAR, _dlt_parent_id VARCHAR)")
    return con


def staged(con: Any, table: str, parents: list[str]) -> bool:
    from dango.ingestion.possible_duplicates import _staging_has_rows

    return _staging_has_rows(con, {STAGING}, table, {"2"}, parents)


def test_staging_rows_of_another_load_do_not_count(staging: Any) -> None:
    staging.execute(f"INSERT INTO {STAGING}.log VALUES ('a', '1')")
    assert not staged(staging, "log", [])
    staging.execute(f"INSERT INTO {STAGING}.log VALUES ('b', '2')")
    assert staged(staging, "log", [])


def test_any_staging_row_of_a_child_table_counts(staging: Any) -> None:
    assert not staged(staging, "log__tags", ["log"])
    staging.execute(f"INSERT INTO {STAGING}.log__tags VALUES ('t', 'a')")
    assert staged(staging, "log__tags", ["log"])


def test_missing_staging_table_does_not_count(staging: Any) -> None:
    assert not staged(staging, "other", [])


def test_staging_table_that_cannot_be_read_counts(staging: Any) -> None:
    staging.execute(f"CREATE TABLE {STAGING}.odd (_dlt_id VARCHAR)")  # no _dlt_load_id column
    assert staged(staging, "odd", [])


def test_save_over_an_unreadable_record_is_never_checked(tmp_path: Path, con: Any) -> None:
    from dango.utils.possible_duplicates import read_warning, save_warning

    path = tmp_path / RECORD
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"dataset": DS, "tables": {"t": ["1"]}, "parents": {"t": []}}))
    save_warning(tmp_path, NAME, DS, {"once": {"1"}}, verify={"once"})
    warning = read_warning(tmp_path, NAME)
    assert warning is not None and warning["verify"] == []

    # So the check after a load cannot remove the warning the unreadable record stood for
    verify(tmp_path, con)
    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"once": ["1"]}


def test_upsert_table_is_never_checked_and_its_query_checks_the_whole_table(
    tmp_path: Path,
) -> None:
    from dango.utils.possible_duplicates import read_warning, save_warning, warning_text

    found = {"log": {"1"}, "log__tags": {"1"}}
    parents = {"log__tags": ["log"]}
    save_warning(tmp_path, NAME, DS, found, parents, verify=set(found), whole=set(found))
    save_warning(tmp_path, NAME, DS, {"log": {"2"}}, verify={"log"})  # stays whole once whole
    warning = read_warning(tmp_path, NAME)

    assert warning is not None and warning["verify"] == []
    assert warning["whole"] == ["log", "log__tags"]
    queries = [q for q in warning_text(warning).splitlines() if "COUNT(*)" in q]
    assert queries and not any("WHERE" in q for q in queries)


@pytest.mark.parametrize("value", ["log", [1]])
def test_bad_whole_list_counts_as_a_record_that_cannot_be_read(tmp_path: Path, value: Any) -> None:
    from dango.utils.possible_duplicates import read_warning

    path = tmp_path / RECORD
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"dataset": DS, "tables": {"log": ["1"]}, "whole": value}))
    warning = read_warning(tmp_path, NAME)

    assert warning is not None and warning["tables"] == {}


def test_upsert_table_keeps_its_whole_query_when_another_table_leaves(
    tmp_path: Path, con: Any
) -> None:
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"twice": {"1"}}, verify={"twice"}, whole={"twice"})
    save_warning(tmp_path, NAME, DS, {"once": {"1"}}, verify={"once"})
    verify(tmp_path, con)

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"twice": ["1"]}
    assert after["whole"] == ["twice"]


def test_table_that_is_upsert_now_moves_to_whole_and_stays(tmp_path: Path, con: Any) -> None:
    from dango.ingestion.possible_duplicates import verify_after_load
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"once": {"1"}, "twice": {"1"}}, verify={"once", "twice"})
    verify_after_load(tmp_path, NAME, lambda: _Unclosed(con), upsert={"once", "other"})

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"once": ["1"], "twice": ["1"]}
    assert after["whole"] == ["once"] and after["verify"] == ["twice"]


def test_nothing_is_checked_when_the_strategies_are_not_known(tmp_path: Path, con: Any) -> None:
    from dango.ingestion.possible_duplicates import verify_after_load
    from dango.utils.possible_duplicates import save_warning

    save_warning(tmp_path, NAME, DS, {"once": {"1"}}, verify={"once"})
    verify_after_load(tmp_path, NAME, lambda: _Unclosed(con), upsert=None)

    after = saved(tmp_path)
    assert after is not None and after["tables"] == {"once": ["1"]}


def test_strategies_that_cannot_be_read_are_not_known() -> None:
    from types import SimpleNamespace

    from dango.ingestion.possible_duplicates import upsert_tables

    assert upsert_tables(SimpleNamespace()) is None
