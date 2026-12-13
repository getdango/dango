"""scripts/prepush.py

Local pre-push check: run the cheap CI gates on changed files before a push.

Usage: python3 scripts/prepush.py [--base REF]
Steps (stop at the first failure): ruff, mypy, repo checks, bandit, related tests.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PY = sys.executable
WIN_PATTERN = re.compile(
    r"psutil|os\.kill|\bsignal\b|\\\?\\|msvcrt|fcntl|flock|start_new_session|process_group|\.resolve\(\)"
)


def git(*args: str) -> str:
    """Run git and return stdout."""
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def changed_files(base: str) -> list[str]:
    """Files changed vs the merge-base (committed plus uncommitted tracked), still existing."""
    mb = git("merge-base", base, "HEAD").strip()
    names = git("diff", "--name-only", "--diff-filter=d", mb).splitlines()
    return sorted(n for n in names if Path(n).exists())


def module_name(path: str) -> str:
    """dango/a/b.py -> dango.a.b (packages: dango.a)."""
    parts = list(Path(path).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def select_tests(files: list[str], tests_root: Path = Path("tests")) -> list[str]:
    """Changed tests, plus tests/unit files named after or importing each changed dango module."""
    selected = {f for f in files if f.startswith("tests/") and f.endswith(".py")}
    mods = {
        (module_name(f), Path(f).stem)
        for f in files
        if f.startswith("dango/") and f.endswith(".py") and Path(f).name != "__init__.py"
    }
    if mods:
        for t in sorted((tests_root / "unit").rglob("test_*.py")):
            text = t.read_text(encoding="utf-8", errors="replace")
            for dotted, stem in mods:
                if stem in t.name or re.search(rf"(?:import|from)\s+{re.escape(dotted)}\b", text):
                    selected.add(t.as_posix())
                    break
    return sorted(p for p in selected if Path(p).exists())


def has_tool(name: str) -> bool:
    """True if a python module is importable."""
    return importlib.util.find_spec(name) is not None


def build_steps(files: list[str]) -> list[tuple[str, list[str] | None, str]]:
    """Ordered (name, argv, skip_reason) steps; argv None means skipped with reason."""
    py = [f for f in files if f.endswith(".py")]
    dango_py = [f for f in py if f.startswith("dango/") and "dlt_sources/" not in f]
    lib = [f for f in py if "dlt_sources/" not in f]
    hdr_py = [f for f in lib if Path(f).name != "__init__.py"]
    doc_py = [f for f in hdr_py if not f.startswith("tests/")]
    md = [f for f in files if Path(f).name == "CLAUDE.md"]
    s: list[tuple[str, list[str] | None, str]] = []

    def add(name: str, argv: list[str], tool: str | None, items: list[str]) -> None:
        """Append a step if there are matching files; mark skipped if the tool is missing."""
        if not items:
            return
        if tool and not has_tool(tool):
            s.append((name, None, f"{tool} not installed"))
        else:
            s.append((name, argv, ""))

    add("ruff check", [PY, "-m", "ruff", "check", *py], "ruff", py)
    add("ruff format", [PY, "-m", "ruff", "format", "--check", *py], "ruff", py)
    add("mypy", [PY, "-m", "mypy", *dango_py], "mypy", dango_py)
    add("file sizes", [PY, "scripts/check_file_sizes.py", *lib], None, lib)
    add("file headers", [PY, "scripts/validate_headers.py", *hdr_py], None, hdr_py)
    add("docstrings", [PY, "scripts/check_docstrings.py", *doc_py], None, doc_py)
    add("claude-md validate", [PY, "scripts/validate_claude_md.py", *md], None, md)
    add("bandit baseline", [PY, "scripts/check_bandit_baseline.py"], "bandit", dango_py)
    return s


MAX_RUNS = 2  # machine-wide cap on concurrent prepush test runs
CHUNK = 400  # max test files per pytest invocation
WAIT_SECONDS = 1800  # bounded wait for a free slot
STALE_SECONDS = 3600


def _try_create(lock: Path) -> bool:
    """Create the lock file exclusively; reclaim it once if it is stale."""
    for _ in range(2):
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime <= STALE_SECONDS:
                    return False
                lock.unlink(missing_ok=True)
            except OSError:
                return False
    return False


def acquire_slot(
    lock_dir: Path | None = None,
    max_runs: int = MAX_RUNS,
    wait: float = WAIT_SECONDS,
    poll: float = 5.0,
) -> Path | None:
    """Take one of max_runs numbered lock files in the temp dir; None if none frees in time."""
    base = lock_dir or Path(tempfile.gettempdir())
    deadline = time.time() + wait
    told = False
    while True:
        for i in range(max_runs):
            lock = base / f"dango-prepush-{i}.lock"
            if _try_create(lock):
                return lock
        if time.time() >= deadline:
            return None
        if not told:
            print(f"waiting for a prepush test slot ({max_runs} max machine-wide)...", flush=True)
            told = True
        time.sleep(poll)


def chunked(items: list[str], size: int | None = None) -> list[list[str]]:
    """Split items into consecutive chunks of at most size (default CHUNK)."""
    size = size or CHUNK
    return [items[i : i + size] for i in range(0, len(items), size)]


def build_env(home: str, root: Path) -> dict[str, str]:
    """Isolated HOME, null keyring, and PYTHONPATH pinned to this worktree root."""
    env = {**os.environ, "HOME": home, "USERPROFILE": home}
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
    old = os.environ.get("PYTHONPATH")
    env["PYTHONPATH"] = str(root) + (os.pathsep + old if old else "")
    return env


def run_tests(tests: list[str], root: Path | None = None) -> int:
    """Run pytest -n 3 in chunks with isolated HOME; the slot lock caps machine load."""
    root = root or Path(__file__).resolve().parents[1]
    lock = acquire_slot()
    if lock is None:
        print(
            f"no prepush test slot freed within {WAIT_SECONDS}s; remove stale dango-prepush-*.lock"
        )
        return 1
    try:
        chunks = chunked(tests)
        with tempfile.TemporaryDirectory(prefix="prepush-home-") as home:
            env = build_env(home, root)
            for n, part in enumerate(chunks, 1):
                print(f"tests chunk {n}/{len(chunks)}: {len(part)} files", flush=True)
                rc = subprocess.run(
                    [PY, "-m", "pytest", "-n", "3", "-q", *part], env=env, cwd=root
                ).returncode
                if rc:
                    print(f"prepush FAILED in tests chunk {n}/{len(chunks)}")
                    return rc
        return 0
    finally:
        lock.unlink(missing_ok=True)


def windows_sensitive(base: str, files: list[str]) -> bool:
    """True if added lines in changed .py files match Windows-only failure patterns."""
    mb = git("merge-base", base, "HEAD").strip()
    py = [f for f in files if f.endswith(".py") and not f.startswith("tests/")]
    if not py:
        return False
    diff = git("diff", "-U0", mb, "--", *py)
    return any(WIN_PATTERN.search(ln) for ln in diff.splitlines() if ln.startswith("+"))


def main(argv: list[str] | None = None) -> int:
    """Run all steps, stop at the first failure."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="origin/v1.0.15")
    args = ap.parse_args(argv)
    files = changed_files(args.base)
    if not files:
        print("prepush OK: 0 files, 0 tests")
        return 0
    steps: list[tuple[str, list[str] | None, str]] = build_steps(files)
    tests = select_tests(files)
    if tests:
        steps.append(("tests", None, "tests"))
    for name, cmd, reason in steps:
        if name == "tests":
            shown = f"{PY} -m pytest -n 3 {' '.join(tests)}"
            t0 = time.time()
            rc = run_tests(tests)
        elif cmd is None:
            print(f"[skip] {name}: {reason}")
            continue
        else:
            shown = " ".join(cmd)
            t0 = time.time()
            rc = subprocess.run(cmd).returncode
        print(f"[{'ok' if rc == 0 else 'FAIL'}] {name} ({time.time() - t0:.1f}s)")
        if rc:
            print(f"prepush FAILED at step '{name}'. Rerun: {shown}")
            return 1
    if windows_sensitive(args.base, files):
        print("Windows-sensitive change: mark the PR ready only after its Windows CI run is green")
    print(f"prepush OK: {len(files)} files, {len(tests)} tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
