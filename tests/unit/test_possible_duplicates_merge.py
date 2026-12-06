"""tests/unit/test_possible_duplicates_merge.py

Merge tables: after a resumed load, a warning stays exactly when the final table has doubled rows.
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

WAREHOUSE = Path("data") / "warehouse.duckdb"
# Where the kill lands: (table, the table's SQL merge step instead of its load file)
KILL_POINTS = [("log", False), ("log__tags", False), ("log", True)]


def prepared(tmp_path: Path, name: str) -> Path:
    project = fc.new_project(tmp_path / "project")
    with fc.in_project(project):
        assert nested.SCENARIOS[name].prepare(project)["status"] == "success"
    return project


def step(project: Path, name: str, which: str = "follow") -> None:
    scenario = nested.SCENARIOS[name]
    operation = scenario.follow if which == "follow" else scenario.run
    assert operation is not None
    with fc.in_project(project):
        assert operation(project)["status"] == "success"


def doubled(project: Path) -> dict[str, set[str]]:
    """The ``_dlt_id`` values stored more than once, by table (only tables that have some)."""
    rows = nested.read(project)
    found = {t: {i for i, n in rows[t].items() if n > 1} for t in nested.TABLES}
    return {t: ids for t, ids in found.items() if ids}


def message_query(project: Path, table: str) -> str:
    from dango.ingestion.possible_duplicates import read_warning, warning_text

    warning = read_warning(project, nested.NAME)
    assert warning is not None
    lines = [line.strip() for line in warning_text(warning).splitlines()]
    # The table's own query (a child table's query also names its root table, in a subquery)
    own = f'COUNT(*) AS copies FROM "{nested.SCHEMA}"."{table}" '
    found = [q for q in lines if q.startswith("SELECT") and own in q]
    assert len(found) == 1, lines
    return found[0]


def run_query(project: Path, query: str) -> Counter:
    con = duckdb.connect(str(project / WAREHOUSE), read_only=True)
    try:
        return Counter(dict(con.execute(query).fetchall()))
    finally:
        con.close()


@pytest.mark.parametrize(("table", "sql"), KILL_POINTS, ids=["log", "log__tags", "log-merge-step"])
@pytest.mark.parametrize("name", nested.MERGE_SCENARIOS)
def test_warning_stays_exactly_when_rows_are_doubled(
    tmp_path: Path, name: str, table: str, sql: bool
) -> None:
    # One load worker: the jobs run one after another, so the kill lands where it is aimed
    project = prepared(tmp_path, name)
    kill(project, name, table, "run", workers=1, sql=sql)

    step(project, name)

    twice = doubled(project)
    saved = record(project)
    warned = set(saved["tables"]) if saved else set()
    assert warned == set(twice), f"doubled: {sorted(twice)}, warned: {sorted(warned)}"
    for warned_table in warned:
        found = run_query(project, message_query(project, warned_table))
        assert set(found) == twice[warned_table]
        assert set(found.values()) == {2}


@pytest.mark.parametrize("name", nested.MERGE_SCENARIOS)
def test_clean_merge_syncs_set_no_warning(tmp_path: Path, name: str) -> None:
    project = prepared(tmp_path, name)
    step(project, name, "run")
    step(project, name)

    assert not doubled(project)
    assert record(project) is None


def test_scd2_record_back_to_an_earlier_version_is_not_counted_as_doubled(tmp_path: Path) -> None:
    from dango.ingestion.possible_duplicates import verify_after_load
    from dango.utils.possible_duplicates import save_warning

    project = fc.new_project(tmp_path / "project")
    with fc.in_project(project):
        for value in ("x", "y", "x"):
            assert nested.scd2_versions(project, value)["status"] == "success"
    con = duckdb.connect(str(project / WAREHOUSE), read_only=True)
    try:
        # dlt itself stores the "x" version twice: retired, then active again (another load)
        repeated = con.execute(
            f'SELECT COUNT(*) FROM "{nested.SCHEMA}"."log" GROUP BY _dlt_id HAVING COUNT(*) > 1'
        ).fetchall()
        (last_load,) = con.execute(
            f'SELECT _dlt_load_id FROM "{nested.SCHEMA}"."log" WHERE _dlt_valid_to IS NULL'
        ).fetchone()
    finally:
        con.close()
    assert repeated == [(2,)]
    assert record(project) is None

    # As if the last load had been resumed: the check after the load must find nothing doubled
    tables = {"log": {last_load}, "log__tags": {last_load}}
    save_warning(project, nested.NAME, nested.SCHEMA, tables, {"log__tags": ["log"]}, set(tables))
    verify_after_load(project, nested.NAME, lambda: duckdb.connect(str(project / WAREHOUSE)))

    assert record(project) is None
