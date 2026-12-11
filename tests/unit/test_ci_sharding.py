"""tests/unit/test_ci_sharding.py

CI test sharding: the file split, the "every test ran exactly once" check, and ci.yml's wiring.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.sharding import _estimate, assign_shards

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts" / "check_test_shards.py"

pytestmark = pytest.mark.unit


def test_assign_shards_balances_by_time_and_keeps_every_file() -> None:
    assigned = assign_shards({"a": 30.0, "b": 10.0, "c": 10.0, "d": 10.0}, 2)
    assert assigned == {"a": 1, "b": 2, "c": 2, "d": 2}


def test_estimate_uses_the_test_count_of_new_files() -> None:
    assert _estimate({"old": 10, "new": 30}, {"old": 10.0}) == {"old": 10.0, "new": 30.0}


def test_assign_shards_does_not_depend_on_collection_order() -> None:
    seconds = {f"f{i}": float(i % 5 + 1) for i in range(50)}
    assert assign_shards(seconds, 3) == assign_shards(dict(reversed(seconds.items())), 3)


def _run_check(tmp_path: Path, collected: list[str], shards: list[list[str]], expected: int):
    def write(name: str, ids: list[str]) -> str:
        path = tmp_path / name
        path.write_text(json.dumps({"ids": ids, "seconds": {}}), encoding="utf-8")
        return str(path)

    reports = [write(f"ran-{i}.json", ids) for i, ids in enumerate(shards)]
    return subprocess.run(
        [sys.executable, str(CHECK), "--shards", str(expected)]
        + ["--all", write("all.json", collected), *reports],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_check_accepts_each_test_once(tmp_path: Path) -> None:
    assert _run_check(tmp_path, ["t1", "t2"], [["t2"], ["t1"]], 2).returncode == 0


@pytest.mark.parametrize(
    ("shards", "expected", "message"),
    [
        ([["t1"], []], 2, "not run by any shard"),
        ([["t1", "t2"], ["t2"]], 2, "run more often than collected"),
        ([["t1", "t2"], ["t3"]], 2, "run more often than collected"),
        ([["t1", "t2"]], 2, "expected 2 shard reports, got 1"),
    ],
)
def test_check_rejects(tmp_path: Path, shards, expected: int, message: str) -> None:
    result = _run_check(tmp_path, ["t1", "t2"], shards, expected)
    assert result.returncode == 1
    assert message in result.stdout


def test_real_shards_run_every_test_once(tmp_path: Path) -> None:
    """The plugin, xdist and the check together, on a small generated suite."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    for name in ("test_a.py", "test_b.py", "test_c.py"):
        body = (
            "import pytest\n"
            "@pytest.mark.parametrize('n', [1, 2])\ndef test_n(n):\n    assert n\n"
            "def test_skip():\n    pytest.skip('x')\n"
        )
        (tmp_path / name).write_text(body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    env["PYTHONPATH"] = str(ROOT)

    def run(*args: str) -> None:
        command = [sys.executable, "-m", "pytest", "-p", "tests.sharding", "-q", *args]
        subprocess.run(command, cwd=tmp_path, env=env, check=True, capture_output=True)

    run("--collect-only", "--shard-report=all.json")
    run("-n", "2", "--dist", "loadfile", "--shard=1/2", "--shard-report=ran-1.json")
    run("--shard=2/2", "--shard-report=ran-2.json")
    command = [sys.executable, str(CHECK), "--shards", "2", "--all", "all.json"]
    command += ["ran-1.json", "ran-2.json"]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stdout
    assert "all 9 collected tests ran exactly once" in result.stdout


def _jobs() -> dict:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return yaml.safe_load(text)["jobs"]


def _commands(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


@pytest.mark.parametrize(
    ("shard_job", "result_job", "check_name"),
    [
        ("test-shard", "test", "Test (Python ${{ matrix.python-version }})"),
        ("test-windows-shard", "test-windows", "Test (Windows, Python 3.12)"),
    ],
)
def test_ci_shard_counts_and_result_job_agree(shard_job, result_job, check_name) -> None:
    jobs = _jobs()
    shards = jobs[shard_job]["strategy"]["matrix"]["shard"]
    total = len(shards)
    assert shards == list(range(1, total + 1))
    assert f"/{total})" in jobs[shard_job]["name"]
    assert f"--shard=${{{{ matrix.shard }}}}/{total} " in _commands(jobs[shard_job])

    result = jobs[result_job]
    assert result["name"] == check_name
    assert shard_job in result["needs"]
    assert result["if"].startswith("always()")
    last = result["steps"][-1]  # runs even when an earlier step failed or the shards did
    assert last["if"] == f"always() && needs.{shard_job}.result != 'success'"
    assert "exit 1" in last["run"]
    assert f"--shards {total} " in _commands(result)


def test_every_required_check_reports_on_a_merge_queue_entry() -> None:
    """A required check that is skipped or never starts on `merge_group` breaks the queue."""
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    triggers = yaml.safe_load(text)[True]  # YAML 1.1 reads the key `on` as true
    assert triggers["merge_group"] == {"types": ["checks_requested"]}

    jobs = _jobs()
    runs_on_merge_group = {
        None,
        "github.event_name != 'schedule'",
        "always() && github.event_name != 'schedule'",
    }
    required = ("css", "lint", "type-check", "test", "security", "sast", "egress")
    for job in (*required, "test-shard"):
        assert jobs[job].get("if") in runs_on_merge_group, job
    # Windows: the gate says yes to every event that is not a pull request.
    assert 'if [ "$EVENT" != "pull_request" ]; then echo "run=true"' in _commands(
        jobs["windows-gate"]
    )
