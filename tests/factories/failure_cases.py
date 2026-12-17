"""tests/factories/failure_cases.py

Runs one failure case (a prepared project, a point, a failure) and checks that no row was lost.

The rule checked after every case: every row that could be read before the run can still be read
in the live table afterwards, unless the new data replaced it the way a finished run would. A row
kept only in a backup table counts as lost (and is named as such). After a failure, the next
normal sync must end exactly where it ends without the failure: no row missing, none twice.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from tests.factories.failure_injection import (
    KILL,
    KILL_EXIT_CODE,
    Injector,
    Point,
    copy_project,
    run_injected,
)

# group (a file name or a table name) -> rows, counted
Snapshot = dict[str, Counter]

REPO_ROOT = Path(__file__).resolve().parents[2]
CHILD_TIMEOUT = 300  # seconds; a child that hangs fails the case instead of the whole run

TELEMETRY_OFF = "telemetry: false\ndlt_telemetry: false\ndbt_telemetry: false\n"
QUIET_ENV = {
    "DO_NOT_TRACK": "1",
    "RUNTIME__DLTHUB_TELEMETRY": "false",
    "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    "DANGO_TELEMETRY": "false",
    "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
}


@dataclass
class Scenario:
    """One operation under test on a prepared project.

    ``prepare`` builds the project as it is just before the run (earlier syncs done, the new input in
    place). ``run`` is the operation; ``follow`` the next normal sync (None: nothing follows). ``read``
    returns the live rows; ``backup_rows`` the rows in backup tables (rows found only there are lost).
    """

    name: str
    prepare: Callable[[Path], None]
    run: Callable[[Path], Any]
    read: Callable[[Path], Snapshot]
    follow: Callable[[Path], Any] | None = None
    backup_rows: Callable[[Path], Counter] | None = None
    whole: bool = False  # the run replaces everything at once: no group may mix old and new
    leftovers: Callable[[Path], list[str]] | None = None  # temporary objects a failed run left
    # Per table, the live rows of the loads Dango's saved possible-duplicates warning names
    warned: Callable[[Path], dict[str, Counter]] | None = None


@dataclass
class References:
    """What the project holds before the run, after a finished run, and after the next sync.

    Every case runs in the same folder (``project``), put back from ``pristine`` first: file
    metadata and dlt state hold absolute paths, so a copy elsewhere would not be the same project.
    """

    project: Path
    pristine: Path
    before: Snapshot
    target: Snapshot
    follow_refs: list[Snapshot]
    points: list[Point]


@dataclass
class Outcome:
    point: Point
    mode: str
    fired: bool
    status: str
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def describe(self) -> str:
        lines = [f"{self.mode} at {self.point.label()} ({self.point.detail}) -> {self.status}"]
        lines += [f"  VIOLATION: {p}" for p in self.problems]
        lines += [f"  note: {n}" for n in self.notes]
        return "\n".join(lines)


def project_env(project: Path) -> dict[str, str]:
    """The environment of one project copy: its own HOME and dlt data folder."""
    return {"HOME": str(project / "home"), "DLT_DATA_DIR": str(project / "dlt_data")}


@contextlib.contextmanager
def in_project(project: Path) -> Iterator[None]:
    """Point HOME and the dlt data folder at *project* while the block runs."""
    saved = {k: os.environ.get(k) for k in [*project_env(project), *QUIET_ENV]}
    os.environ.update({**project_env(project), **QUIET_ENV})
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def new_project(root: Path) -> Path:
    """An empty project folder with telemetry off in its own HOME."""
    (root / "data").mkdir(parents=True)
    (root / "home" / ".dango").mkdir(parents=True)
    (root / "home" / ".dango" / "config.yml").write_text(TELEMETRY_OFF, encoding="utf-8")
    return root


def status_of(result: Any, error: str | None) -> str:
    if error is not None:
        return f"raised {error}"
    if isinstance(result, dict):
        return str(result.get("status"))
    return "returned"


def assert_released(project: Path) -> None:
    """No connection of an earlier step may still hold the warehouse open in this process.

    DuckDB keeps one database object per file while any connection to it is open, and a new
    connection would reuse it, contents and all, even after the file was replaced.
    """
    path = project / "data" / "warehouse.duckdb"
    if not path.exists():
        return
    try:
        duckdb.connect(str(path), read_only=True).close()
    except duckdb.ConnectionException as exc:
        raise AssertionError(f"a connection to {path} was left open: {exc}") from None


def reset(refs: References) -> Path:
    """Put the prepared project back in its folder, as it was before the run."""
    assert_released(refs.project)
    if refs.project.exists():
        shutil.rmtree(refs.project)
    return copy_project(refs.pristine, refs.project)


def references(scenario: Scenario, workdir: Path) -> References:
    """Prepare the project once, then record a run without failures and the follow-up references."""
    project = new_project(workdir / "project")
    with in_project(project):
        scenario.prepare(project)
        before = scenario.read(project)
    refs = References(project, workdir / "pristine", before, {}, [], [])
    copy_project(project, refs.pristine)
    with in_project(project):
        injector = Injector()
        result, error = run_injected(injector, lambda: scenario.run(project))
        assert error is None and status_of(result, None) == "success", (
            f"{scenario.name}: the run without failures must succeed, got {status_of(result, error)}"
        )
        refs.target, refs.points = scenario.read(project), injector.points
        assert refs.target != before, f"{scenario.name}: the run must change something"
        if scenario.follow is not None:
            scenario.follow(project)
            refs.follow_refs.append(scenario.read(project))
            reset(refs)
            scenario.follow(project)
            refs.follow_refs.insert(0, scenario.read(project))
    return refs


def _rows(counter: Counter) -> str:
    return ", ".join(f"{row}x{n}" if n > 1 else str(row) for row, n in sorted(counter.items()))[
        :300
    ]


def check_after_run(
    scenario: Scenario, refs: References, after: Snapshot, succeeded: bool, backups: Counter
) -> list[str]:
    """Rows that could be read before and are gone (or doubled) after the run."""
    if succeeded:
        return [] if after == refs.target else [f"reported success but holds {after}"]
    if scenario.whole and after not in (refs.before, refs.target):
        mixed = [g for g in set(after) | set(refs.before) if after.get(g) != refs.before.get(g)]
        if any(after.get(g) != refs.target.get(g) for g in mixed):
            return [f"failed run left a mix of old and new data: {after}"]
    problems = []
    for group in sorted(set(refs.before) | set(refs.target) | set(after)):
        old = refs.before.get(group, Counter())
        new = refs.target.get(group, Counter())
        now = after.get(group, Counter())
        if now in (old, new):
            continue
        lost = old - now
        if lost:
            only_backup = lost & backups
            if only_backup:
                problems.append(f"{group}: rows kept only in a backup table: {_rows(only_backup)}")
            if lost - only_backup:
                problems.append(f"{group}: rows lost: {_rows(lost - only_backup)}")
        doubled = now - (old | new)
        if doubled:
            problems.append(f"{group}: rows doubled or unknown: {_rows(doubled)}")
    return problems


def check_after_follow(
    refs: References, after: Snapshot, warned: dict[str, Counter] | None = None
) -> list[str]:
    """The next normal sync must end where it ends without the failure.

    One exception, the documented residual of ``possible_duplicates.py``: a kill after a load job
    committed but before dlt marked it done makes the next sync run that job again. Extra rows are
    accepted only as further copies written by a load the saved warning names for that table
    (*warned*: per table, the live rows whose ``_dlt_load_id`` the warning lists); any other extra
    row, or any missing one, is a violation.
    """
    if not refs.follow_refs or after in refs.follow_refs:
        return []
    expected = refs.follow_refs[-1]
    problems: list[str] = []
    accepted: list[str] = []
    for group in sorted(set(expected) | set(after)):
        want, got = expected.get(group, Counter()), after.get(group, Counter())
        if want - got:
            problems.append(f"next sync: {group}: rows missing: {_rows(want - got)}")
        from_warned = (warned or {}).get(group, Counter())
        repeated = from_warned - Counter(set(from_warned))  # a warned load's copies past its first
        extra = got - want
        if extra - repeated:
            problems.append(f"next sync: {group}: rows doubled or extra: {_rows(extra - repeated)}")
        elif extra:
            accepted.append(group)
    if not problems and accepted:
        return []  # only the warned residual: the warning names those tables and loads
    return problems or [f"next sync ended with {after}"]


def _run_in_child(scenario_ref: str, project: Path, point: Point) -> tuple[bool, str]:
    """Run the operation in a new process that kills itself at *point*."""
    env = {**os.environ, **QUIET_ENV, **project_env(project)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
    env["PYTHONUTF8"] = "1"  # the child prints emoji; a Windows pipe would use the ANSI code page
    command = [
        sys.executable,
        "-m",
        "tests.factories.failure_kill_child",
        scenario_ref,
        str(project),
        point.key,
        str(point.occurrence),
    ]
    # Our own interpreter and module, fixed arguments
    done = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=CHILD_TIMEOUT,
        check=False,
    )
    if done.returncode == KILL_EXIT_CODE:
        return True, "killed"
    return False, child_end(done.returncode, done.stdout + done.stderr)


def child_end(code: int, output: str) -> str:
    """How a kill child ended that did not end at its point (exit code 0: it never reached it)."""
    tail = output.strip().splitlines()[-3:]
    if code == 0:
        return f"child ended without reaching the point: {tail}"
    # Any other code: the child failed, before the point or in the kill itself (0xC0000005 is a crash)
    return f"child exited {code} ({code & 0xFFFFFFFF:#010x}), not {KILL_EXIT_CODE}: {tail}"


def run_case(
    scenario: Scenario,
    refs: References,
    point: Point,
    mode: str,
    scenario_ref: str = "",
) -> Outcome:
    """Put the prepared project back, fail the run at *point*, then check it and the next sync."""
    project = reset(refs)
    with in_project(project):
        if mode == KILL:
            fired, status = _run_in_child(scenario_ref, project, point)
        else:
            injector = Injector(mode=mode, target=(point.key, point.occurrence))
            result, error = run_injected(injector, lambda: scenario.run(project))
            fired, status = injector.fired is not None, status_of(result, error)
        outcome = Outcome(point, mode, fired, status)
        if not fired:
            outcome.problems.append(f"the point was not reached ({status})")
            return outcome
        after = read_live(scenario, project, outcome)
        if after is None:
            return outcome
        backups = scenario.backup_rows(project) if scenario.backup_rows else Counter()
        outcome.problems += check_after_run(scenario, refs, after, status == "success", backups)
        if backups:
            outcome.notes.append(f"backup table left with {sum(backups.values())} row(s)")
        left = scenario.leftovers(project) if scenario.leftovers else []
        if left:
            outcome.notes.append(f"left behind: {', '.join(left)}")
            # Their names carry the second they were made; a real next sync starts later than that
            time.sleep(1.05 - time.time() % 1)
        if scenario.follow is not None:
            try:
                scenario.follow(project)
            except Exception as exc:  # the next sync failing is itself a finding
                outcome.problems.append(f"next sync raised {type(exc).__name__}: {exc}")
                return outcome
            followed = read_live(scenario, project, outcome, "next sync: ")
            if followed is not None:
                warned = scenario.warned(project) if scenario.warned else None
                outcome.problems += check_after_follow(refs, followed, warned)
    return outcome


def read_live(scenario: Scenario, project: Path, outcome: Outcome, when: str = "") -> Any:
    """The live rows, or None (and a problem on *outcome*) when they cannot be read at all."""
    try:
        return scenario.read(project)
    except Exception as exc:  # a missing or broken warehouse loses every row
        outcome.problems.append(
            f"{when}live table unreadable ({type(exc).__name__}: {exc}): every row lost"
        )
        return None


def scenario_failures(
    module: Any,
    name: str,
    mode: str,
    cache: dict[str, References],
    workdir: Callable[[str], Path],
    choose: Callable[[list[Point]], list[Point]],
) -> tuple[list[str], int]:
    """Run every chosen point of one scenario with one failure; the cases that broke the rule.

    *cache* keeps the prepared project of each scenario for the module; *workdir* makes a folder.
    Returns the failure descriptions and the number of cases run.
    """
    scenario = module.SCENARIOS[name]
    if name not in cache:
        cache[name] = references(scenario, workdir(name))
    refs = cache[name]
    points = choose(refs.points)
    assert points, f"{name}: the run reached no write"
    ref = f"{module.__name__}:{name}"
    broken = [run_case(scenario, refs, point, mode, ref) for point in points]
    return [o.describe() for o in broken if o.problems], len(points)
