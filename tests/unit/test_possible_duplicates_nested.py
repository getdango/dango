"""tests/unit/test_possible_duplicates_nested.py

A resumed load that writes child-table rows twice (lists inside append rows) must warn about them.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import duckdb
import pytest

from tests.factories import failure_cases as fc
from tests.factories import nested_log_scenarios as nested
from tests.unit.test_possible_duplicates_kill import kill, record

pytestmark = pytest.mark.unit

NAME = "native-nested-log-sync"
SCENARIO = nested.SCENARIOS[NAME]


def prepared(tmp_path: Path) -> Path:
    project = fc.new_project(tmp_path / "project")
    with fc.in_project(project):
        assert SCENARIO.prepare(project)["status"] == "success"
    return project


def follow(project: Path) -> None:
    assert SCENARIO.follow is not None
    with fc.in_project(project):
        assert SCENARIO.follow(project)["status"] == "success"


def doubled(project: Path) -> dict[str, set[str]]:
    """The ``_dlt_id`` values stored more than once, by table."""
    rows = nested.read(project)
    return {t: {i for i, n in rows[t].items() if n > 1} for t in nested.TABLES}


def query_for(project: Path, table: str) -> str:
    from dango.ingestion.possible_duplicates import read_warning, warning_text

    warning = read_warning(project, nested.NAME)
    assert warning is not None
    lines = [line.strip() for line in warning_text(warning).splitlines()]
    found = [q for q in lines if q.startswith("SELECT") and f'"{nested.SCHEMA}"."{table}" ' in q]
    assert len(found) == 1, lines
    return found[0]


def run_query(project: Path, query: str) -> Counter:
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return Counter(dict(con.execute(query).fetchall()))
    finally:
        con.close()


@pytest.mark.parametrize("table", ["log__tags", "log__notes__words"])
def test_resumed_child_table_job_sets_the_warning(tmp_path: Path, table: str) -> None:
    # One load worker: the root table's job is done and marked before the child's job starts
    project = prepared(tmp_path)
    kill(project, NAME, table, "run", workers=1)

    follow(project)

    twice = doubled(project)
    assert twice[table], "the resumed child job wrote its rows a second time"
    assert not twice["log"], "the root rows are stored once"
    saved = record(project)
    assert saved is not None, "the sync that resumed the child job must save the warning"
    assert list(saved["tables"]) == [table]
    # The ready-made query finds exactly the doubled child rows, each stored twice
    found = run_query(project, query_for(project, table))
    assert set(found) == twice[table]
    assert set(found.values()) == {2}


def test_child_job_started_but_not_committed_sets_no_warning(tmp_path: Path) -> None:
    project = prepared(tmp_path)
    kill(project, NAME, "log__tags", "run", where="started", workers=1)

    follow(project)

    assert not any(doubled(project).values())
    assert record(project) is None
