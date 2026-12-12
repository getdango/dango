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
    assert last["if"].startswith(f"always() && needs.{shard_job}.result != 'success'")
    assert "exit 1" in last["run"]
    assert f"--shards {total} " in _commands(result)


def test_every_required_check_reports_on_a_merge_queue_entry() -> None:
    """A required check that is skipped or never starts on `merge_group` breaks the queue."""
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    triggers = yaml.safe_load(text)[True]  # YAML 1.1 reads the key `on` as true
    assert triggers["merge_group"] == {"types": ["checks_requested"]}

    jobs = _jobs()
    runs_on_merge_group = {"github.event_name != 'schedule' && " + DRAFT}
    required = ("css", "lint", "type-check", "security", "sast", "egress")
    for job in required:
        assert jobs[job].get("if") in runs_on_merge_group, job
    for job in ("test", "test-shard"):  # these also skip on push (the queue tested that commit)
        assert jobs[job].get("if") in {
            "github.event_name != 'schedule' && github.event_name != 'push' && " + DRAFT,
            "always() && github.event_name != 'schedule' && github.event_name != 'push' && "
            + DRAFT,
        }, job
    # Windows: the gate says yes to every event but a push.
    assert _commands(jobs["windows-gate"]).strip().endswith('echo "run=true" >> "$GITHUB_OUTPUT"')


# --- CI tiers: cheap on pull requests, complete in the merge queue -------------------------------

REQUIRED_PYTHONS = ("3.11", "3.12", "3.13")
PRIMARY = "3.12"


DRAFT = "(github.event_name != 'pull_request' || github.event.pull_request.draft == false)"


def _evaluate(
    expression: str, *, event: str, python: str = "", result: str = "success", draft: bool = False
):
    """Evaluate the small subset of GitHub expression syntax that ci.yml uses."""
    text = str(expression).strip()
    if text.startswith("${{"):
        text = text[3:-2].strip()
    text = text.replace("fromJSON(", "(").replace("always()", "True")
    text = text.replace("!=", "\0NE").replace("!", " not ").replace("\0NE", "!=")
    text = text.replace("&&", " and ").replace("||", " or ")
    text = text.replace("github.event.pull_request.draft", repr(draft)).replace("false", "False")
    text = text.replace("github.event_name", repr(event))
    text = text.replace("matrix.python-version", repr(python))
    text = text.replace("needs.test-shard.result", repr(result))
    gate_runs = "false" if event == "push" else "true"  # windows-gate's rule
    text = text.replace("needs.windows-gate.outputs.run", repr(gate_runs))
    text = text.replace("needs.windows-gate.result", repr("success"))
    return eval(text, {"__builtins__": {}})  # noqa: S307 - our own workflow file


def _python_versions(event: str) -> list[str]:
    raw = _jobs()["test-shard"]["strategy"]["matrix"]["python-version"]
    return json.loads(_evaluate(raw, event=event)) if isinstance(raw, str) else raw


def _job_runs(job: dict, event: str, python: str = "", draft: bool = False) -> bool:
    if "if" not in job:
        return True
    return bool(_evaluate(job["if"], event=event, python=python, draft=draft))


def _step_runs(step: dict, event: str, python: str, result: str = "success") -> bool:
    return (
        bool(_evaluate(step["if"], event=event, python=python, result=result))
        if "if" in step
        else True
    )


def _raw_workflow() -> str:
    return (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


def test_required_test_checks_report_on_pull_request_and_merge_group() -> None:
    jobs = _jobs()
    aggregate = jobs["test"]
    assert aggregate["strategy"]["matrix"]["python-version"] == list(REQUIRED_PYTHONS)
    assert aggregate["name"] == "Test (Python ${{ matrix.python-version }})"
    assert jobs["test-windows"]["name"] == "Test (Windows, Python 3.12)"
    for event in ("pull_request", "merge_group"):
        assert _job_runs(aggregate, event), event  # one check per Python, never skipped
    # Windows reports on pull requests, merge groups and dispatch; skipped only on a push or a draft.
    assert "windows-gate" in jobs["test-windows"]["needs"]


def test_merge_group_tests_cannot_depend_on_pull_request_or_be_skipped() -> None:
    jobs = _jobs()
    for name in ("test-shard", "test", "windows-gate", "test-windows-shard", "test-windows"):
        for event in ("merge_group", "workflow_dispatch"):
            assert _job_runs(jobs[name], event), (name, event)
    gate = _commands(jobs["windows-gate"])
    assert gate.strip().splitlines()[-1] == 'echo "run=true" >> "$GITHUB_OUTPUT"'
    assert "merge_group" not in gate  # no event-specific exclusion beyond push
    windows = jobs["test-windows-shard"]
    assert windows["if"] == "needs.windows-gate.outputs.run == 'true'"
    assert windows["runs-on"] == "windows-latest"
    # Nothing a merge_group run executes may be conditional on a pull request: the only places the
    # word appears are the PR-only cost cuts, which evaluate to the full matrix for other events.
    for event in ("merge_group", "workflow_dispatch"):
        assert _python_versions(event) == list(REQUIRED_PYTHONS)
        for step in jobs["test"]["steps"][:-1]:  # the last one is the failure step, below
            assert _step_runs(step, event, PRIMARY) or "Runs in the merge queue" in step["name"]
        assert not _step_runs(
            next(s for s in jobs["test"]["steps"] if s.get("name") == "Runs in the merge queue"),
            event,
            "3.11",
        )
        last = jobs["test"]["steps"][-1]
        assert _step_runs(last, event, "3.11", result="failure")  # a failed shard still fails it


def test_merge_group_matrix_has_every_python_and_windows() -> None:
    assert _python_versions("merge_group") == list(REQUIRED_PYTHONS)
    jobs = _jobs()
    assert jobs["test-windows-shard"]["runs-on"] == "windows-latest"
    assert _job_runs(jobs["test-windows"], "merge_group")
    # windows-gate says yes to everything but a push.
    assert _commands(jobs["windows-gate"]).strip().endswith('echo "run=true" >> "$GITHUB_OUTPUT"')


def test_pull_request_shards_only_python_312() -> None:
    assert _python_versions("pull_request") == [PRIMARY]
    assert "merge_group" in yaml.safe_load(_raw_workflow())[True]


@pytest.mark.parametrize("python", ["3.11", "3.13"])
def test_pull_request_other_pythons_run_and_pass_with_a_note(python: str) -> None:
    steps = _jobs()["test"]["steps"]
    note = next(s for s in steps if s.get("name") == "Runs in the merge queue")
    assert "runs in the merge queue" in note["run"]
    assert "GITHUB_STEP_SUMMARY" in note["run"]
    assert _step_runs(note, "pull_request", python)
    for step in steps:
        if step is note:
            continue
        # With no shard artifacts for this Python, nothing that needs them runs, and the
        # failure step (guarding the 3.12 shards) cannot fail the job.
        if step.get("uses", "").startswith("actions/download-artifact") or "run" in step:
            if step.get("uses", "").startswith("actions/checkout"):
                continue
            assert not _step_runs(step, "pull_request", python, result="failure"), step
    for step in steps:
        assert "continue-on-error" not in step or step["name"] == "Assertion-less tests"
    job = _jobs()["test"]
    assert _job_runs(job, "pull_request", python)  # not skipped: a real, passing job
    # ... and 3.12 on a pull request still runs the real checks.
    assert _step_runs(steps[-1], "pull_request", PRIMARY, result="failure")


def test_pull_request_runs_windows_on_every_non_draft_pr() -> None:
    jobs = _jobs()
    gate = _commands(jobs["windows-gate"])
    for gone in ("HAS_LABEL", "windows_exclusions", "gh api", "files"):
        assert gone not in gate  # no path or label rule any more
    assert _evaluate(jobs["test-windows-shard"]["if"], event="pull_request") is True
    assert jobs["test-windows-shard"]["strategy"]["matrix"]["shard"] == [1, 2, 3]
    assert _job_runs(jobs["windows-gate"], "pull_request", draft=False)
    assert _job_runs(jobs["test-windows"], "pull_request", draft=False)
    assert not _job_runs(jobs["test-windows"], "pull_request", draft=True)
    assert not _job_runs(jobs["test-windows"], "push")


def test_push_does_not_rerun_the_suite_and_other_jobs_still_run() -> None:
    jobs = _jobs()
    for name in ("test-shard", "test"):
        assert not _job_runs(jobs[name], "push"), name
    assert 'if [ "$EVENT" = "push" ]; then echo "run=false"' in _commands(jobs["windows-gate"])
    for name in ("css", "lint", "type-check", "security", "sast", "egress", "llm-checks"):
        assert _job_runs(jobs[name], "push"), name
        assert not _job_runs(jobs[name], "schedule"), name
    assert "workflow_dispatch" in yaml.safe_load(_raw_workflow())[True]
    assert "schedule" in yaml.safe_load(_raw_workflow())[True]


def test_ci_documents_the_tier_rule_and_the_on_demand_full_run() -> None:
    assert _raw_workflow().startswith("# CI cost rule")
    for doc in ("CONTRIBUTING.md", "CLAUDE.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert "gh workflow run ci.yml --ref" in text, doc
        assert "runs in the merge queue" in text, doc


def test_draft_pull_requests_skip_every_job_and_ready_for_review_runs_them() -> None:
    text = _raw_workflow()
    triggers = yaml.safe_load(text)[True]
    assert "ready_for_review" in triggers["pull_request"]["types"]
    jobs = _jobs()
    for name, job in jobs.items():
        if name == "test-windows-shard":
            continue  # runs only on the gate's output, which a skipped gate leaves empty
        assert "draft == false" in job["if"], name  # every job, including the gate and Windows
        assert not _job_runs(job, "pull_request", "3.12", draft=True), name
        assert _job_runs(job, "pull_request", "3.12", draft=False) or name.startswith(
            "test-windows"
        ), name
    # The gate output of a draft is empty, so the Windows shards cannot start either.
    assert jobs["test-windows-shard"]["if"] == "needs.windows-gate.outputs.run == 'true'"


@pytest.mark.parametrize("event", ["merge_group", "workflow_dispatch"])
def test_draft_rule_does_not_affect_merge_group_or_dispatch(event: str) -> None:
    for name, job in _jobs().items():
        if name == "test-windows-shard":
            continue
        for draft in (False, True):  # no pull request, so the flag is empty in real runs
            assert _job_runs(job, event, "3.12", draft=draft), (name, event)


def test_schedule_is_unaffected_by_the_draft_rule() -> None:
    jobs = _jobs()
    assert _job_runs(jobs["windows-gate"], "schedule")
    assert _job_runs(jobs["test-windows"], "schedule")
    assert not _job_runs(jobs["test"], "schedule")
