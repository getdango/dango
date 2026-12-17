"""tests/unit/test_failure_injection_harness.py

Positive controls for the failure-injection harness: it stops a run where it is told to, a kill
throws away uncommitted work, and the row check reports lost, doubled and backup-only rows.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from collections import Counter
from pathlib import Path

import duckdb
import pytest

from tests.factories import failure_file_scenarios as files
from tests.factories.failure_cases import (
    REPO_ROOT,
    Outcome,
    References,
    Scenario,
    check_after_follow,
    check_after_run,
    child_end,
    read_live,
    references,
    run_case,
)
from tests.factories.failure_injection import (
    EXCEPTION,
    INTERRUPT,
    KILL,
    KILL_EXIT_CODE,
    PERSISTENT,
    InjectedFailure,
    Injector,
    Point,
    _shape,
    first_and_batch_occurrences,
    kill_points,
    kill_points_first_and_last,
)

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


# A process like a killed sync: a DuckDB write committed, a statement still running on another
# thread, an atexit handler and a ``finally`` waiting. The kill must end it with the kill code and run
# none of them.
KILLED = textwrap.dedent(
    """
    import atexit, sys, threading
    from pathlib import Path
    import duckdb
    from tests.factories.failure_injection import hard_kill

    marks = Path(sys.argv[1])
    atexit.register(lambda: (marks / "atexit").write_text("ran"))
    con = duckdb.connect(str(marks / "w.duckdb"))
    con.execute("CREATE TABLE t AS SELECT 1 AS x")
    running = threading.Event()

    def work():
        cursor = con.cursor()
        running.set()
        cursor.execute("SELECT count(*) FROM range(10000000000)").fetchall()

    threading.Thread(target=work, daemon=True).start()
    running.wait()
    try:
        hard_kill()
    finally:
        (marks / "finally").write_text("ran")
    """
)


def test_a_hard_kill_ends_with_its_code_and_runs_no_cleanup(tmp_path: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    for n in range(5):  # on Windows os._exit ended such a process with 0xC0000005 now and then
        marks = tmp_path / str(n)
        marks.mkdir()
        # Our own interpreter, fixed script
        done = subprocess.run(
            [sys.executable, "-c", KILLED, str(marks)],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            timeout=120,
            check=False,
        )
        assert done.returncode == KILL_EXIT_CODE, done.stderr.decode(errors="replace")
        assert not (marks / "atexit").exists() and not (marks / "finally").exists()
        con = duckdb.connect(str(marks / "w.duckdb"), read_only=True)
        try:
            assert con.execute("SELECT x FROM t").fetchall() == [(1,)]  # committed: kept
        finally:
            con.close()


def test_a_child_that_did_not_end_at_its_point_is_reported_with_its_code() -> None:
    # callers read an empty text as success, so a crash must never produce one
    assert "0xc0000005" in child_end(0xC0000005, "last line")
    assert "without reaching the point" in child_end(0, "")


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


@pytest.mark.parametrize(("mode", "second_fails"), [(EXCEPTION, False), (PERSISTENT, True)])
def test_a_persistent_failure_comes_back_on_a_retry(mode: str, second_fails: bool) -> None:
    injector = Injector(mode=mode, target=("k", 1))
    with pytest.raises(InjectedFailure):
        injector.reach("k", "sql", False, "first try", InjectedFailure)
    injector.reach("other", "sql", False, "another write", InjectedFailure)  # never fails
    if second_fails:
        with pytest.raises(InjectedFailure):
            injector.reach("k", "sql", False, "retry", InjectedFailure)
    else:
        injector.reach("k", "sql", False, "retry", InjectedFailure)


def test_a_batch_gets_the_same_key_whatever_its_statement_order() -> None:
    """dlt sends its CREATE TABLE statements as one batch, and their order is not fixed.

    The key must not depend on that order, or a point recorded in one run is not found in the next.
    """
    data = 'CREATE TABLE "s"."log" ("id" BIGINT, "_dlt_load_id" VARCHAR)'
    dlt_table = 'CREATE TABLE IF NOT EXISTS "s"."_dlt_version" ("version" BIGINT)'
    assert _shape(f"{data};\n{dlt_table};") == _shape(f"{dlt_table};\n{data};")
    # a single statement keeps the key it had
    assert _shape('DELETE FROM "s"."t" WHERE 1=1;') == "DELETE FROM ?.?"
    assert _shape("COMMIT") == "COMMIT"


def test_every_occurrence_of_a_batch_is_chosen() -> None:
    """Two batches with the same kinds of statement share a key; each is still a case of its own."""
    batch = "s.f|sql:CREATE TABLE ?.? + CREATE TABLE IF"
    single = "s.f|sql:INSERT INTO ?.?"
    points = [
        Point(batch, 1, "sql", False, "first batch"),
        Point(single, 1, "sql", False, "insert"),
        Point(batch, 2, "sql", False, "second batch"),
        Point(single, 2, "sql", False, "insert again"),
    ]
    chosen = [p.label() for p in first_and_batch_occurrences(points)]
    assert chosen == [f"{batch}#1", f"{single}#1", f"{batch}#2"]


def test_a_later_occurrence_after_a_commit_is_a_kill_point_of_its_own() -> None:
    """V4-5: the same write again after a transaction committed runs against another warehouse
    state, so it is a case of its own; without a commit in between it is not."""
    write = "s.f|file:replace"
    commit = "s.g|sql:COMMIT"
    points = [
        Point(write, 1, "file", False, "first write"),
        Point(write, 2, "file", False, "same state"),
        Point("s.g|sql:BEGIN TRANSACTION", 1, "sql", False, "begin"),
        Point("s.g|sql:CREATE TABLE ?.?", 1, "sql", True, "in the transaction"),
        Point(commit, 1, "sql", False, "commit"),
        Point(write, 3, "file", False, "after the commit"),
        Point(write, 4, "file", False, "after the commit, same state"),
        Point(commit, 2, "sql", False, "commit"),
        Point(write, 5, "file", False, "after the second commit"),
    ]
    assert [p.label() for p in kill_points(points)] == [
        f"{write}#1",
        "s.g|sql:BEGIN TRANSACTION#1",
        f"{write}#3",
        f"{write}#5",
    ]
    # the file scenarios keep the edges of each loop: the first and the last
    assert [p.label() for p in kill_points_first_and_last(points)] == [
        f"{write}#1",
        "s.g|sql:BEGIN TRANSACTION#1",
        f"{write}#5",
    ]


def test_a_warehouse_that_cannot_be_read_counts_as_every_row_lost(tmp_path: Path) -> None:
    def gone(project: Path) -> dict[str, Counter]:
        raise duckdb.IOException("the warehouse file is missing")

    scenario = Scenario(name="gone", prepare=print, run=print, read=gone)
    outcome = Outcome(Point("k", 1, "sql", False, "a write"), EXCEPTION, True, "raised")
    assert read_live(scenario, tmp_path, outcome) is None
    assert any("live table unreadable" in p and "every row lost" in p for p in outcome.problems)


def test_next_sync_duplicates_pass_only_as_copies_from_a_warned_load() -> None:
    """The possible-duplicates residual: a kill between a job's commit and dlt marking it done makes
    the next sync run it again; Dango warns about exactly that table and load. Only that passes."""
    want = Counter({(i, f"l{i}"): 1 for i in range(1, 9)})
    refs = References(Path("p"), Path("q"), {}, {}, [{"log": want}], [])
    doubled = {"log": want + Counter({(i, f"l{i}"): 1 for i in (6, 7, 8)})}
    load = Counter({(i, f"l{i}"): 2 for i in (6, 7, 8)})  # both copies carry the warned load id

    assert check_after_follow(refs, doubled, {"log": load}) == []
    assert check_after_follow(refs, doubled, None) != []  # no warning saved
    assert check_after_follow(refs, doubled, {"events": load}) != []  # another table warned
    once = Counter({(i, f"l{i}"): 1 for i in (6, 7, 8)})  # the warned load wrote them only once
    assert check_after_follow(refs, doubled, {"log": once}) != []
    partly = Counter({(6, "l6"): 2, (7, "l7"): 2, (8, "l8"): 1})
    assert check_after_follow(refs, doubled, {"log": partly}) != []
    missing = {"log": doubled["log"] - Counter({(1, "l1"): 1})}
    assert check_after_follow(refs, missing, {"log": load}) != []  # a lost row still fails
