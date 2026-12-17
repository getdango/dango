"""tests/unit/test_failure_injection_warned.py

The kill harness accepts a next sync's extra rows only as further copies from a load Dango's saved
possible-duplicates warning names for that table, in the scenario's dataset
(``failure_dlt_scenarios.warned()`` with ``check_after_follow``). Checked on a real dlt warehouse:
no warning, a warning for another load, table or dataset, and copies from a third load all fail.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from dango.utils.possible_duplicates import clear_warning, save_warning
from tests.factories import failure_dlt_scenarios as dlt
from tests.factories.failure_cases import References, check_after_follow, in_project, new_project

pytestmark = pytest.mark.unit


def _sql(project: Path, query: str) -> list[tuple]:
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"))
    try:
        return con.execute(query).fetchall()
    finally:
        con.close()


def _copy_log_rows(project: Path, load_id: str) -> None:
    """Copies of log rows 6..8 carrying *load_id*: a job run twice (the warned residual) when it is
    the rows' own load, a re-read from an old position (a cursor bug) when it is another."""
    cols = [r[0] for r in _sql(project, "DESCRIBE raw_ev.log")]
    picked = ", ".join(f"'{load_id}'" if c == "_dlt_load_id" else f'"{c}"' for c in cols)
    _sql(
        project, f"INSERT INTO raw_ev.log SELECT {picked} FROM raw_ev.log WHERE id BETWEEN 6 AND 8"
    )


@pytest.mark.parametrize("copies_from", ["own load", "third load"])
def test_only_copies_from_the_warned_load_of_that_table_pass(
    tmp_path: Path, copies_from: str
) -> None:
    project = new_project(tmp_path / "project")
    with in_project(project):
        assert dlt.sync(project, "native", dlt.BEFORE, dlt.MIXED)["status"] == "success"
        assert dlt.sync(project, "native", dlt.NOW, dlt.MIXED)["status"] == "success"
        refs = References(project, tmp_path / "q", {}, {}, [dlt.read(project)], [])
        load_a = _sql(project, "SELECT _dlt_load_id FROM raw_ev.log WHERE id = 1")[0][0]
        load_b = _sql(project, "SELECT _dlt_load_id FROM raw_ev.log WHERE id = 6")[0][0]
        _copy_log_rows(project, load_b if copies_from == "own load" else "9999999999.1")
        after = dlt.read(project)

        def verdict(dataset: str, found: dict[str, set[str]] | None) -> list[str]:
            clear_warning(project, dlt.NAME)
            if found is not None:
                save_warning(project, dlt.NAME, dataset, found)
            return check_after_follow(refs, after, dlt.warned(project))

        assert verdict(dlt.SCHEMA, None) != []  # no warning
        assert verdict(dlt.SCHEMA, {"log": {load_a}}) != []  # another load
        assert verdict(dlt.SCHEMA, {"events": {load_b}}) != []  # another table
        assert verdict("raw_other", {"log": {load_b}}) != []  # another dataset
        if copies_from == "own load":
            assert verdict(dlt.SCHEMA, {"log": {load_b}}) == []  # the warned residual
        else:  # a third load's copies never pass, whichever load is warned
            assert verdict(dlt.SCHEMA, {"log": {load_b}}) != []
            assert verdict(dlt.SCHEMA, {"log": {"9999999999.1"}}) != []
