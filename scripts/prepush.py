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


def run_tests(tests: list[str]) -> int:
    """Run pytest -n 3 with isolated HOME, null keyring and a temp-dir lock."""
    lock = Path(tempfile.gettempdir()) / "dango-prepush.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        age = time.time() - lock.stat().st_mtime
        if age < 3600:
            print(f"another prepush/test run holds {lock}; remove it if stale")
            return 1
        lock.unlink()
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with tempfile.TemporaryDirectory(prefix="prepush-home-") as home:
            env = {**os.environ, "HOME": home, "USERPROFILE": home}
            env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
            cmd = [PY, "-m", "pytest", "-n", "3", "-q", *tests]
            return subprocess.run(cmd, env=env).returncode
    finally:
        os.close(fd)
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
        print("Windows-sensitive change: mark the PR ready only after the Windows CI run is green")
    print(f"prepush OK: {len(files)} files, {len(tests)} tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
