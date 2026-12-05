"""tests/unit/test_install_ps1_global.py

install.ps1 global mode: the user scripts folder it looks up, and what it says about conflicts.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

TEXT = (Path(__file__).resolve().parents[2] / "install.ps1").read_text(encoding="utf-8")


def _lookup_code() -> str:
    """The Python one-liner install.ps1 runs to find the user scripts folder."""
    found = re.search(r'^\s*\$encoded = & \$PythonCmd -c "([^"$`]+)"\s*$', TEXT, re.M)
    assert found, "the user scripts folder lookup was not found in install.ps1"
    return found.group(1)


def _run(code: str, user_base: Path) -> str:
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONUSERBASE": str(user_base), "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    return proc.stdout.strip()


def _lookup(user_base: Path, setup: str = "") -> str:
    """Run the lookup and decode its output the way install.ps1 does."""
    printed = _run(setup + _lookup_code(), user_base)
    # PowerShell reads it in the console code page, so only ASCII arrives unchanged.
    assert printed.isascii(), printed
    return base64.b64decode(printed, validate=True).decode("utf-8")


def test_lookup_prints_the_folder_pip_puts_user_scripts_in(tmp_path: Path) -> None:
    expected = _run(
        "import sysconfig; "
        "print(sysconfig.get_path('scripts', sysconfig.get_preferred_scheme('user')))",
        tmp_path,
    )
    assert Path(expected).is_relative_to(tmp_path)  # PYTHONUSERBASE took effect
    assert os.path.normpath(_lookup(tmp_path)) == os.path.normpath(expected)


def test_lookup_follows_the_windows_user_scheme_when_that_is_the_platforms(tmp_path: Path) -> None:
    # Stand in for Windows on any OS: make nt_user the preferred scheme before the lookup runs.
    windows = "import sysconfig; sysconfig.get_preferred_scheme = lambda key: 'nt_user'; "
    expected = _run("import sysconfig; print(sysconfig.get_path('scripts', 'nt_user'))", tmp_path)
    version = sysconfig.get_config_var("py_version_nodot_plat") or ""
    assert Path(expected) == tmp_path / f"Python{version}" / "Scripts"
    assert os.path.normpath(_lookup(tmp_path, windows)) == os.path.normpath(expected)


def test_lookup_keeps_a_non_ascii_user_folder_intact(tmp_path: Path) -> None:
    user_base = tmp_path / "Jos\u00e9 \u0418\u0432\u0430\u043d"
    assert Path(_lookup(user_base)).is_relative_to(user_base)
    assert (
        "$userScriptsDir = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded))"
        in TEXT
    )


def test_global_option_does_not_claim_a_conflict_check() -> None:
    start = TEXT.index("function Get-InstallMode")
    menu = TEXT[start : TEXT.index("\n}\n", start)]
    assert "check for conflicts before installing" not in menu
    assert "May upgrade packages that other Python programs use" in menu  # the risk is still said
    assert "does not check for conflicts" in menu
