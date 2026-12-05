"""tests/unit/test_failure_injection_harness.py

Positive controls for the failure-injection harness: it stops a run where it is told to, a kill
throws away uncommitted work, and the row check reports lost, doubled and backup-only rows.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import duckdb
import pytest

from tests.factories import failure_file_scenarios as files
from tests.factories.failure_cases import (
    References,
    Scenario,
    check_after_run,
    references,
    run_case,
)
from tests.factories.failure_injection import EXCEPTION, INTERRUPT, KILL

pytestmark = pytest.mark.unit

NAME = "csv-plain-sync-no-removal"
REF = f"{files.__name__}:{NAME}"


def _refs(tmp_path: Path) -> References:
    return references(files.SCENARIOS[NAME], tmp_path)


def _point(refs: References, part: str, occurrence: int = 1):
    return next(p for p in refs.points if part in p.key and p.occurrence == occurrence)


def test_an_exception_at_a_write_stops_that_write(tmp_path: Path) -> None:
    refs = _refs(tmp_path)
    point = _point(refs, "_load_new_file|sql:INSERT INTO")  # c.csv, the only new file
    outcome = run_case(files.SCENARIOS[NAME], refs, point, EXCEPTION, REF)
    assert outcome.fired and outcome.status == "partial"
    # the next sync loaded it, so the rows are there now
    assert files.read(refs.project)["c.csv"] == Counter({(5, "e"): 1})


def test_a_kill_inside_a_transaction_keeps_nothing_of_it(tmp_path: Path) -> None:
    refs = _refs(tmp_path)
    point = _point(refs, "_load_new_file|sql:COMMIT")
    scenario = files.SCENARIOS[NAME]
    plain = Scenario(name=NAME, prepare=scenario.prepare, run=scenario.run, read=scenario.read)
    outcome = run_case(plain, refs, point, KILL, REF)
    assert outcome.fired and outcome.status == "killed", outcome.describe()
    assert "c.csv" not in files.read(refs.project)  # the insert was not committed
    con = duckdb.connect(str(refs.project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        paths = [p for (p,) in con.execute("SELECT file_path FROM _dango_file_metadata").fetchall()]
    finally:
        con.close()
    assert not any(p.endswith("c.csv") for p in paths)


def test_an_interrupt_is_seen_as_one(tmp_path: Path) -> None:
    refs = _refs(tmp_path)
    point = _point(refs, "_load_new_file|sql:BEGIN TRANSACTION")
    outcome = run_case(files.SCENARIOS[NAME], refs, point, INTERRUPT, REF)
    assert outcome.fired and outcome.status in ("interrupted", "raised KeyboardInterrupt")


def test_a_run_that_loses_rows_is_reported(tmp_path: Path) -> None:
    """A run that moves the live table away before a write that fails must break the rule."""
    scenario = files.SCENARIOS[NAME]
    live = f'"{files.SCHEMA}"."{files.NAME}"'

    def careless(project: Path) -> dict[str, str]:
        con = duckdb.connect(str(project / "data" / "warehouse.duckdb"))
        try:
            con.execute(f"ALTER TABLE {live} RENAME TO old_copy")
            con.execute(
                f"CREATE TABLE {live} AS SELECT * REPLACE ('new' AS item) "
                f'FROM "{files.SCHEMA}".old_copy'
            )
            con.execute(f'DROP TABLE "{files.SCHEMA}".old_copy')
        finally:
            con.close()
        return {"status": "success"}

    broken = Scenario(name="careless", prepare=scenario.prepare, run=careless, read=files.read)
    refs = references(broken, tmp_path)
    point = _point(refs, "sql:CREATE TABLE")
    outcome = run_case(broken, refs, point, EXCEPTION)
    assert any("rows lost" in p for p in outcome.problems), outcome.describe()


def test_the_check_names_lost_doubled_and_backup_only_rows() -> None:
    before = {"a.csv": Counter({(1, "a"): 1, (2, "b"): 1}), "b.csv": Counter({(3, "c"): 1})}
    target = {"a.csv": Counter({(1, "a"): 1, (2, "b"): 1}), "b.csv": Counter({(3, "x"): 1})}
    refs = References(Path("p"), Path("q"), before, target, [], [])
    scenario = Scenario(name="s", prepare=print, run=print, read=dict)

    after = {"a.csv": Counter({(1, "a"): 2, (2, "b"): 1})}  # b.csv gone, a row of a.csv twice
    problems = check_after_run(scenario, refs, after, False, Counter({(3, "c"): 1}))
    assert any("a.csv: rows doubled" in p for p in problems)
    assert any("b.csv: rows kept only in a backup table" in p for p in problems)

    problems = check_after_run(scenario, refs, {"a.csv": before["a.csv"]}, False, Counter())
    assert any("b.csv: rows lost" in p for p in problems)

    # old data or new data, per file: both keep every row
    assert check_after_run(scenario, refs, before, False, Counter()) == []
    assert check_after_run(scenario, refs, target, False, Counter()) == []
    assert check_after_run(scenario, refs, before, True, Counter()) != []  # success must be new
