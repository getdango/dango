"""tests/unit/test_install_ps1_shadowed.py

install.ps1 global mode when an older ``dango`` earlier on PATH would answer instead of the one
just installed. Checked structurally (PowerShell is not run here).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

TEXT = (Path(__file__).resolve().parents[2] / "install.ps1").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = TEXT.index(f"function {name} {{")
    return TEXT[start : TEXT.index("\n}\n", start)]


def test_the_found_dango_is_compared_with_the_one_just_installed() -> None:
    body = _function("Install-DangoGlobal")
    on_path = body[body.index("Get-Command dango") :]
    assert re.search(r"Test-Path \$script:DangoExe", on_path)
    assert "-not (Test-SameFile $found.Source $script:DangoExe)" in on_path
    # the saved PATH is checked here too, and the folder offered
    shadowed = on_path[: on_path.index("# If dango already in PATH")]
    assert "Test-OnSavedPath $userScriptsDir" in shadowed
    assert "Add-UserPathEntry $userScriptsDir" in shadowed
    # both are named, and the new install is the one this window then uses
    assert "$($script:ShadowedDango)" in on_path and "$($script:DangoExe)" in on_path
    assert '$env:Path = "$userScriptsDir;$env:Path"' in on_path


def test_ready_to_use_is_not_said_before_the_comparison() -> None:
    body = _function("Install-DangoGlobal")
    assert body.index("$script:ShadowedDango =") < body.index("installed and ready to use!")


def test_no_closing_message_says_dango_works_everywhere_when_shadowed() -> None:
    success = _function("Write-GlobalSuccess")
    claim = success.index('works from anywhere!" -ForegroundColor Green')
    assert "$script:ShadowedDango" in success[:claim]
    assert "Write-ShadowedDangoNote" in success
    # the install-only path of global mode says it too
    assert TEXT.count("Write-ShadowedDangoNote") >= 3  # the definition and both endings
