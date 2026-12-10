"""tests/unit/test_windows_exclusions.py

The Windows exclusion list names only tests that exist, and each entry has a reason.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import windows_exclusions

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def _collected(paths: list[str]) -> set[str]:
    """Every test id in *paths*, collected with the exclusion list turned off."""
    env = {**os.environ, "DANGO_ALL_TESTS": "1", "PYTHONUTF8": "1"}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *paths],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=600,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-4000:]
    return {line for line in done.stdout.splitlines() if "::" in line}


def _stale(entries: set[str], collected: set[str]) -> list[str]:
    return sorted(
        entry
        for entry in entries
        if not any(windows_exclusions.is_excluded(nodeid, {entry}) for nodeid in collected)
    )


def test_no_entry_is_stale() -> None:
    groups = windows_exclusions.tests_by_reason().values()
    files = sorted({path for group in groups for path in group})
    assert [path for path in files if not (ROOT / path).is_file()] == []
    assert _stale(windows_exclusions.excluded_ids(), _collected(files)) == []


def test_whole_files_exist_and_are_not_also_listed_by_test() -> None:
    listed = {path for group in windows_exclusions.tests_by_reason().values() for path in group}
    for path in windows_exclusions.whole_files():
        assert (ROOT / path).is_file(), path
        assert path not in listed, path


def test_every_entry_has_a_reason_and_is_listed_once() -> None:
    by_reason = windows_exclusions.tests_by_reason()
    reasons = [*windows_exclusions.whole_files().values(), *by_reason]
    assert all(reason.strip() for reason in reasons)
    entries = [
        f"{path}::{name}"
        for group in by_reason.values()
        for path, names in group.items()
        for name in names
    ]
    assert len(entries) == len(set(entries))


@pytest.mark.parametrize(
    ("platform", "override", "expected"),
    [("linux", None, False), ("win32", None, True), ("win32", "1", False)],
    ids=["linux", "windows", "windows-with-override"],
)
def test_the_list_applies_on_windows_only(
    monkeypatch: pytest.MonkeyPatch, platform: str, override: str | None, expected: bool
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    if override is None:
        monkeypatch.delenv("DANGO_ALL_TESTS", raising=False)
    else:
        monkeypatch.setenv("DANGO_ALL_TESTS", override)
    assert windows_exclusions.active() is expected


@pytest.mark.parametrize(
    "text",
    ["tests:\n  a reason:\n    x.py: [t]\n  a reason:\n    y.py: [u]\n", "tests: {}\ntests: {}\n"],
    ids=["group", "section"],
)
def test_a_repeated_key_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="duplicate key"):
        windows_exclusions.load(text)


def test_a_stale_entry_is_reported() -> None:
    """The check itself: a renamed test, a gone parameter and a live one."""
    collected = {"tests/unit/test_a.py::test_one[x]", "tests/unit/test_a.py::TestB::test_two"}
    entries = {
        "tests/unit/test_a.py::test_one",
        "tests/unit/test_a.py::test_one[gone]",
        "tests/unit/test_a.py::TestB::test_two",
        "tests/unit/test_a.py::test_renamed",
    }
    assert _stale(entries, collected) == [
        "tests/unit/test_a.py::test_one[gone]",
        "tests/unit/test_a.py::test_renamed",
    ]
