"""tests/unit/test_failure_injection_state_writes.py

A failure at any write of a user, generated or state file (error, Ctrl+C or hard kill) keeps the old content, and the next run writes the new.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.factories import failure_injection as fi
from tests.factories.failure_cases import CHILD_TIMEOUT, QUIET_ENV, REPO_ROOT
from tests.factories.state_write_scenarios import SCENARIOS
from tests.factories.write_injection import injecting

pytestmark = pytest.mark.unit

CASES = [(name, mode) for name in SCENARIOS for mode in (fi.EXCEPTION, fi.INTERRUPT, fi.KILL)]


@pytest.fixture(scope="module")
def recorded() -> dict[str, list[fi.Point]]:
    return {}


def _file_points(name: str, root: Path) -> list[fi.Point]:
    """Every file write, rename and delete one normal run of the scenario makes."""
    SCENARIOS[name].prepare(root)
    injector = fi.Injector()
    with injecting(injector):
        SCENARIOS[name].run(root)
    return [point for point in injector.points if point.kind == "file"]


def _fail_in_process(name: str, root: Path, mode: str, point: fi.Point) -> str:
    injector = fi.Injector(mode=mode, target=(point.key, point.occurrence))
    with injecting(injector):
        try:
            SCENARIOS[name].run(root)
        except BaseException:  # the injected error or interrupt: what is left on disk is checked
            pass
    return "" if injector.fired else "the point was not reached"


def _kill_in_child(name: str, root: Path, point: fi.Point) -> str:
    env = {**os.environ, **QUIET_ENV}
    env["PYTHONUTF8"] = (
        "1"  # a child that prints emoji would fail on a Windows pipe (ANSI code page)
    )
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
    command = [
        sys.executable,
        "-m",
        "tests.factories.state_write_scenarios",
        name,
        str(root),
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
    if done.returncode == fi.KILL_EXIT_CODE:
        return ""
    tail = (done.stdout + done.stderr).strip().splitlines()[-3:]
    return f"child exited {done.returncode} without reaching the point: {tail}"


@pytest.mark.parametrize(("name", "mode"), CASES)
def test_failed_write_keeps_the_old_file(
    name: str,
    mode: str,
    recorded: dict[str, list[fi.Point]],
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    if name not in recorded:
        recorded[name] = _file_points(name, tmp_path_factory.mktemp(f"{name}-record"))
    points = recorded[name]
    assert any(point.key.endswith("|file:write") for point in points), points

    scenario = SCENARIOS[name]
    failures = []
    for point in points:
        root = tmp_path_factory.mktemp(name)
        scenario.prepare(root)
        if mode == fi.KILL:
            not_reached = _kill_in_child(name, root, point)
        else:
            not_reached = _fail_in_process(name, root, mode, point)
        if not_reached:
            failures.append(f"{point.label()}: {not_reached}")
            continue
        failures += [f"{point.label()} {mode}: {p}" for p in scenario.check(root)]
        scenario.run(root)  # the next normal run
        failures += [f"{point.label()} {mode}, next run: {p}" for p in scenario.check_final(root)]
    assert not failures, "\n".join(failures)
