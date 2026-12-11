"""tests/unit/test_local_test_limits.py

Tests of tests/local_limits.py: each runs pytest on a small generated suite.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.local_limits import FULL_RUN_TESTS, LARGE_RUN_TESTS, MAX_WORKERS, try_lock

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]

_CONFTEST = """
import pytest
from tests import local_limits

@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config):
    local_limits.cap_workers(config)

@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    local_limits.register(config)
"""


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    """The environment of a developer's shell, whatever runs these tests."""
    prefixes = ("PYTEST_", "COV_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(prefixes)}
    env.pop("CI", None)
    env.pop("DANGO_FULL_TESTS", None)
    env["PYTHONPATH"] = str(ROOT)
    env["DANGO_TEST_LOCK_FILE"] = str(tmp_path / "large-run.lock")
    env.update(extra)
    return env


def _suite(tmp_path: Path, body: str) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (suite / "conftest.py").write_text(_CONFTEST, encoding="utf-8")
    (suite / "test_generated.py").write_text("import os\nimport pytest\n" + body, encoding="utf-8")
    return suite


def _many(count: int) -> str:
    return f"@pytest.mark.parametrize('n', range({count}))\ndef test_n(n):\n    pass\n"


def _pytest(suite: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args]
    return subprocess.run(
        command,
        cwd=suite,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


_WORKER_COUNT = """
def test_count():
    with open("workers.txt", "w") as f:
        f.write(os.environ["PYTEST_XDIST_WORKER_COUNT"])
"""


@pytest.mark.parametrize(
    ("n", "auto", "ci", "workers", "capped"),
    [
        ("5", "", False, MAX_WORKERS, True),
        ("auto", "5", False, MAX_WORKERS, True),
        ("logical", "5", False, MAX_WORKERS, True),
        ("auto", "2", False, 2, False),
        ("2", "", False, 2, False),
        ("5", "", True, 5, False),
        ("auto", "5", True, 5, False),
    ],
)
def test_worker_cap(
    tmp_path: Path, n: str, auto: str, ci: bool, workers: int, capped: bool
) -> None:
    extra = {"PYTEST_XDIST_AUTO_NUM_WORKERS": auto} if auto else {}
    if ci:
        extra["CI"] = "true"
    suite = _suite(tmp_path, _WORKER_COUNT)
    result = _pytest(suite, _env(tmp_path, **extra), "-n", n)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (suite / "workers.txt").read_text() == str(workers)
    assert (f"capped at {MAX_WORKERS} workers" in result.stderr) is capped


def test_the_repository_conftest_applies_the_limits(tmp_path: Path) -> None:
    probe = f"{(ROOT / 'tests/unit/test_local_test_limits.py').as_posix()}::test_probe"
    result = _pytest(ROOT, _env(tmp_path), probe, "-n", "5")
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-1500:]
    assert f"capped at {MAX_WORKERS} workers" in result.stderr


def test_probe() -> None:
    """Run in a child process by the test above."""


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one-process", "xdist"])
def test_a_run_of_most_of_the_suite_is_refused(tmp_path: Path, workers: tuple[str, ...]) -> None:
    body = _many(FULL_RUN_TESTS + 1) + "def test_ran():\n    open('ran', 'w').close()\n"
    suite = _suite(tmp_path, body)
    result = _pytest(suite, _env(tmp_path), *workers)
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, output[-2000:]
    assert f"more than {FULL_RUN_TESTS}" in output
    assert "workflow_dispatch" in output
    assert "INTERNALERROR" not in output
    assert not (suite / "ran").exists()


def test_only_the_selected_tests_count(tmp_path: Path) -> None:
    suite = _suite(tmp_path, _many(FULL_RUN_TESTS + 1) + "def test_one():\n    pass\n")
    result = _pytest(suite, _env(tmp_path), "-k", "test_one")
    assert result.returncode == 0, result.stdout[-2000:]


def test_collect_only_is_not_refused(tmp_path: Path) -> None:
    suite = _suite(tmp_path, _many(FULL_RUN_TESTS + 1))
    result = _pytest(suite, _env(tmp_path), "--collect-only")
    assert result.returncode == 0, result.stdout[-2000:]


@pytest.mark.parametrize("extra", [{"DANGO_FULL_TESTS": "1"}, {"CI": "true"}], ids=["full", "ci"])
def test_a_full_run_is_allowed(tmp_path: Path, extra: dict[str, str]) -> None:
    suite = _suite(tmp_path, _many(FULL_RUN_TESTS + 1))
    result = _pytest(suite, _env(tmp_path, **extra), "-n", "2")
    assert result.returncode == 0, result.stdout[-2000:]
    assert f"{FULL_RUN_TESTS + 1} passed" in result.stdout


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one-process", "xdist"])
def test_a_second_large_run_is_refused(tmp_path: Path, workers: tuple[str, ...]) -> None:
    suite = _suite(tmp_path, _many(LARGE_RUN_TESTS + 1))
    env = _env(tmp_path)
    fd, _ = try_lock(Path(env["DANGO_TEST_LOCK_FILE"]))
    assert fd is not None
    try:
        # DANGO_FULL_TESTS does not skip the lock.
        env["DANGO_FULL_TESTS"] = "1"
        result = _pytest(suite, env, *workers)
        in_ci = _pytest(suite, {**env, "CI": "true"}, *workers)
    finally:
        os.close(fd)
    output = result.stdout + result.stderr
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, output[-2000:]
    assert "another run of more than" in output
    assert f"pid {os.getpid()} in " in output
    assert "INTERNALERROR" not in output
    assert in_ci.returncode == 0, in_ci.stdout[-2000:]
    after = _pytest(suite, env, *workers)
    assert after.returncode == 0, after.stdout[-2000:]


def test_a_small_run_does_not_need_the_lock(tmp_path: Path) -> None:
    suite = _suite(tmp_path, _many(LARGE_RUN_TESTS))
    env = _env(tmp_path)
    fd, _ = try_lock(Path(env["DANGO_TEST_LOCK_FILE"]))
    assert fd is not None
    try:
        result = _pytest(suite, env)
    finally:
        os.close(fd)
    assert result.returncode == 0, result.stdout[-2000:]


_HOLD_THE_LOCK = """
import sys, time
from pathlib import Path
from tests.local_limits import try_lock

fd, _ = try_lock(Path(sys.argv[1]))
print("held" if fd is not None else "busy", flush=True)
time.sleep(120)
"""


def test_a_killed_run_releases_the_lock(tmp_path: Path) -> None:
    env = _env(tmp_path)
    path = Path(env["DANGO_TEST_LOCK_FILE"])
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_THE_LOCK, str(path)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        assert try_lock(path)[0] is None
    finally:
        holder.kill()  # SIGKILL / TerminateProcess: no cleanup code runs
        holder.wait(timeout=60)
        if holder.stdout is not None:
            holder.stdout.close()
    suite = _suite(tmp_path, _many(LARGE_RUN_TESTS + 1))
    result = _pytest(suite, env)
    assert result.returncode == 0, result.stdout[-2000:]


_TMP_PATHS = """
def test_passes(tmp_path):
    (tmp_path / "passed").touch()

def test_fails(tmp_path):
    (tmp_path / "failed").touch()
    assert False
"""


def _kept(root: Path, name: str) -> int:
    return len([p for p in root.glob(f"pytest-of-*/pytest-[0-9]*/**/{name}") if p.is_file()])


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one-process", "xdist"])
@pytest.mark.parametrize("ci", [False, True], ids=["local", "ci"])
def test_temp_directory_retention(tmp_path: Path, workers: tuple[str, ...], ci: bool) -> None:
    root = tmp_path / "temproot"
    root.mkdir()
    extra = {"PYTEST_DEBUG_TEMPROOT": str(root)}
    if ci:
        extra["CI"] = "true"
    suite = _suite(tmp_path, _TMP_PATHS)
    for _ in range(2):
        result = _pytest(suite, _env(tmp_path, **extra), *workers)
        assert result.returncode == 1, result.stdout + result.stderr
    # In CI pytest's own defaults apply: everything of both runs is kept.
    assert _kept(root, "failed") == (2 if ci else 1)
    assert _kept(root, "passed") == (2 if ci else 0)
