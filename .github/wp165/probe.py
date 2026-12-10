""".github/wp165/probe.py

WP-165 PROBE (temporary, not for merge): repeat the hard-kill children of the failure-injection
tests and count how each one ends, with the exit method chosen by WP165_EXIT.

Usage: python .github/wp165/probe.py <method> <rounds> <outdir> <budget_seconds>
<method>: os_exit | terminate (hard kill at every kill point), normal (no kill: the run ends and the
child returns 0 through a normal interpreter exit).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from tests.factories import failure_cases as fc
from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_injection import KILL_EXIT_CODE, Point, kill_points

NAMES = ("dlt-replace-plain-sync", "dlt-staged-full-refresh", "native-plain-sync")


def child_env(project: Path, method: str) -> dict[str, str]:
    """The child environment of the tests, plus faulthandler and the exit method."""
    env = {**os.environ, **fc.QUIET_ENV, **fc.project_env(project)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(fc.REPO_ROOT), env.get("PYTHONPATH")]))
    env["PYTHONUTF8"] = "1"
    env["PYTHONFAULTHANDLER"] = "1"
    env["WP165_EXIT"] = "terminate" if method == "terminate" else "os_exit"
    env["_NT_SYMBOL_PATH"] = "srv*C:\\symbols*https://msdl.microsoft.com/download/symbols"
    return env


def run(command: list[str], env: dict[str, str]) -> tuple[int, str, float]:
    """Run one child; its exit code, full output and duration (a hung child is killed: code -9)."""
    start = time.monotonic()
    proc = subprocess.Popen(
        command,
        cwd=fc.REPO_ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        out, err = proc.communicate(timeout=fc.CHILD_TIMEOUT)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
        code = -9
    return code, out + "\n--- stderr ---\n" + err, time.monotonic() - start


def integrity(scenario: fc.Scenario, refs: fc.References, project: Path) -> list[str]:
    """What the test would check after a kill: rows after the run, then after the next sync."""
    with fc.in_project(project):
        try:
            after = scenario.read(project)
        except Exception as exc:
            return [f"live table unreadable: {type(exc).__name__}: {exc}"]
        problems = fc.check_after_run(scenario, refs, after, False, Counter())
        if scenario.follow is not None:
            try:
                scenario.follow(project)
                problems += fc.check_after_follow(refs, scenario.read(project))
            except Exception as exc:
                problems.append(f"next sync raised {type(exc).__name__}: {exc}")
    return problems


AV = "code c0000005"  # cdb: "Access violation - code c0000005 (first chance)"
CDB = r"C:\Program Files (x86)\Windows Kits\10\Debuggers\x64\cdb.exe"


def wrap(command: list[str], method: str, outdir: Path) -> list[str]:
    """Under cdb: break on the first access violation and print the native stack and modules."""
    if method != "cdb":
        return command
    script = outdir / "cdb.txt"
    if not script.exists():
        script.write_text('sxe -c ".lastevent;r;kn 60;~*kn 12;lm;q" av\ng\n', encoding="utf-8")
    child = str(fc.REPO_ROOT / ".github" / "wp165" / "os_exit_child.py")
    return [CDB, "-G", "-cf", str(script), command[0], child, *command[2:]]


def odd(method: str, code: int, output: str, expected: int) -> bool:
    """True when the child did not end as expected (under cdb: when an access violation broke in)."""
    if method == "cdb":
        return AV in output or code == "hung"
    return code != expected


def main(method: str, rounds: int, outdir: Path, budget: float, names: list[str]) -> int:
    """Repeat every kill point *rounds* times (until *budget* seconds) and count exit codes."""
    outdir.mkdir(parents=True, exist_ok=True)
    work = Path(os.environ.get("RUNNER_TEMP", outdir)) / f"wp165-{method}"
    deadline = time.monotonic() + budget
    results: list[dict] = []
    codes: Counter = Counter()
    for name in [n for n in names if n != "marker"]:
        scenario = scenarios.SCENARIOS[name]
        refs = fc.references(scenario, work / name)
        points = kill_points(refs.points)
        if method == "normal":
            points = [Point("never|never", 1, "sql", False, "no kill")] * len(points)
        for rnd in range(rounds):
            for point in points:
                if time.monotonic() > deadline:
                    break
                project = fc.reset(refs)
                command = [
                    sys.executable,
                    "-m",
                    "tests.factories.failure_kill_child",
                    f"{scenarios.__name__}:{name}",
                    str(project),
                    point.key,
                    str(point.occurrence),
                ]
                code, output, secs = run(wrap(command, method, outdir), child_env(project, method))
                if method == "cdb":
                    code = "av" if AV in output else ("hung" if code == -9 else "no-av")
                    if not results:
                        (outdir / "sample_cdb.txt").write_text(output, encoding="utf-8")
                codes[code] += 1
                entry = {"name": name, "round": rnd, "point": point.label(), "code": code}
                entry["secs"] = round(secs, 1)
                expected = 0 if method == "normal" else KILL_EXIT_CODE
                if odd(method, code, output, expected):
                    n = len([r for r in results if r.get("log")])
                    log = outdir / f"odd_{n:03d}_{code}.txt"
                    log.write_text(output, encoding="utf-8")
                    entry["log"] = log.name
                    if method != "cdb":
                        entry["integrity"] = integrity(scenario, refs, project)
                    print(json.dumps(entry), flush=True)
                results.append(entry)
        print(f"{name}: done, codes so far {dict(codes)}", flush=True)
    # The marker child (test_possible_duplicates_*): the kill comes from a dlt load worker thread
    if "marker" in names and method != "normal":
        import shutil

        base = work / "marker"
        live, saved = base / "live", base / "saved"
        fc.new_project(live)
        with fc.in_project(live):
            scenarios.SCENARIOS["dlt-plain-sync"].prepare(live)
        shutil.copytree(live, saved)
        for rnd in range(rounds * 10):
            if time.monotonic() > deadline:
                break
            # dlt state holds the project's absolute path: always run in the same folder
            shutil.rmtree(live)
            shutil.copytree(saved, live)
            command = [
                sys.executable,
                "-m",
                "tests.factories.marker_kill_child",
                "dlt-plain-sync",
                str(live),
                "log",
                "run",
            ]
            code, output, secs = run(wrap(command, method, outdir), child_env(live, method))
            if method == "cdb":
                code = "av" if AV in output else ("hung" if code == -9 else "no-av")
            codes[f"marker:{code}"] += 1
            entry = {"name": "marker", "round": rnd, "code": code, "secs": round(secs, 1)}
            if odd(method, code, output, KILL_EXIT_CODE):
                n = len([r for r in results if r.get("log")])
                log = outdir / f"odd_{n:03d}_{code}.txt"
                log.write_text(output, encoding="utf-8")
                entry["log"] = log.name
                print(json.dumps(entry), flush=True)
            results.append(entry)
        print(f"marker: done, codes so far {dict(codes)}", flush=True)
    summary = {"method": method, "children": len(results), "codes": dict(codes)}
    (outdir / "results.json").write_text(
        json.dumps({"summary": summary, "runs": results}, indent=1)
    )
    print("SUMMARY", json.dumps(summary), flush=True)
    return 0


if __name__ == "__main__":
    chosen = sys.argv[5].split(",") if len(sys.argv) > 5 else [*NAMES, "marker"]
    sys.exit(main(sys.argv[1], int(sys.argv[2]), Path(sys.argv[3]), float(sys.argv[4]), chosen))
