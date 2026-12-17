"""tests/unit/test_no_direct_exit_in_tests.py

A test child that simulates a kill ends with hard_kill(), never os._exit(<nonzero>).

On Windows os._exit is ExitProcess, which runs DuckDB's DLL shutdown code and now and then
access-violates (exit code 3221225477 instead of the code the test asserts, WP-165). hard_kill() in
tests/factories/failure_injection.py is TerminateProcess there, what a real kill is.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

UNIT = Path(__file__).resolve().parent
# A nonzero exit code (anything but a literal 0); child scripts sit inside strings, so scan text.
_DIRECT_EXIT = re.compile(r"os\._exit\(\s*(?!0\s*\))")

#: file -> why a nonzero os._exit stays. The watchdog is no simulated kill: it ends a hung child
#: on POSIX (the file is skipped on Windows) and no DuckDB is loaded there.
ALLOWED = {"test_file_source_real_signal.py": "POSIX-only watchdog for a hung signal child"}


def _hits(text: str) -> list[int]:
    return [i for i, line in enumerate(text.splitlines(), 1) if _DIRECT_EXIT.search(line)]


def test_no_test_calls_os_exit_with_a_nonzero_code() -> None:
    found = {
        f"{path.name}:{n}"
        for path in sorted(UNIT.rglob("*.py"))
        if path.name != Path(__file__).name and path.name not in ALLOWED
        for n in _hits(path.read_text(encoding="utf-8"))
    }
    assert not found, f"use hard_kill(code) from tests.factories.failure_injection: {sorted(found)}"


def test_the_scan_sees_a_direct_exit() -> None:
    assert _hits("    os._exit(9)\n    os._exit( 137 )\nx = 1\n") == [1, 2]
    assert _hits("os._exit(0)\nhard_kill(9)\n") == []
