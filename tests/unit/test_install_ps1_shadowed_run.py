"""tests/unit/test_install_ps1_shadowed_run.py

install.ps1's global install, run in PowerShell with a stand-in for Python and pip, when
another ``dango`` is first on PATH. Windows only; the answer to "add to PATH?" is always "n",
so the machine's saved PATH is read and never written.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform != "win32", reason="runs install.ps1 in Windows PowerShell"),
]

TEXT = (Path(__file__).resolve().parents[2] / "install.ps1").read_text(encoding="utf-8")

_FUNCTIONS = (
    "Write-Success",
    "Write-Error-Message",
    "Write-Warning-Message",
    "Write-Info",
    "Write-Step",
    "Test-SameFile",
    "Test-OnSavedPath",
    "Add-UserPathEntry",
    "Write-ShadowedDangoNote",
    "Install-DangoGlobal",
)

_HARNESS = r"""
function Read-Answer {
    param([string]$Name, [string]$Prompt, [string]$Default, [string]$Pattern)
    Write-Host "ASKED $Name"
    return 'n'
}
function Fake-Python {
    $global:LASTEXITCODE = 0
    $line = $args -join ' '
    if ($line -match 'sys\.prefix') { return '0' }
    if ($line -match 'sysconfig') {
        return [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($env:FAKE_SCRIPTS))
    }
}
$script:DangoSpec = 'getdango'
$script:DangoSource = 'PyPI'
$script:DangoFrom = ''
$script:PathWasAdded = $false
$script:ShadowedDango = $null
$result = Install-DangoGlobal -PythonCmd 'Fake-Python'
Write-ShadowedDangoNote
Write-Host "RESULT=$result"
Write-Host "SHADOWED=$($script:ShadowedDango)"
Write-Host "FIRST=$(($env:Path -split ';')[0])"
"""


def _run(tmp_path: Path, other: bytes) -> tuple[str, Path, Path]:
    """Install with a different folder's ``dango.exe`` (contents: new + *other*) first on PATH."""
    system = Path(os.environ["SystemRoot"]) / "System32"
    program = (system / "where.exe").read_bytes()  # any real program will do for "--version"
    scripts, older = tmp_path / "scripts", tmp_path / "older"
    scripts.mkdir()
    older.mkdir()
    (scripts / "dango.exe").write_bytes(program)
    (older / "dango.exe").write_bytes(program + other)

    functions = [
        re.search(rf"^function {name} \{{.*?^\}}\n", TEXT, re.M | re.S).group(0)
        for name in _FUNCTIONS
    ]
    script = tmp_path / "harness.ps1"
    script.write_text("\n".join(functions) + _HARNESS, encoding="utf-8-sig")
    powershell = shutil.which("powershell")
    assert powershell
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PATH", "PSMODULEPATH")}
    env["PATH"] = f"{older};{system}"
    env["FAKE_SCRIPTS"] = str(scripts)
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env=env,
        capture_output=True,
        timeout=120,
    )
    output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
    assert proc.returncode == 0 and "RESULT=" in output, output
    return output, scripts, older


def test_a_different_dango_first_on_path_is_named_and_the_folder_offered(tmp_path: Path) -> None:
    output, scripts, older = _run(tmp_path, other=b"older")

    assert "A different 'dango' is earlier on your PATH" in output
    assert "ASKED DANGO_INSTALL_ADD_TO_PATH" in output
    assert "add it too" in output
    assert "RESULT=True" in output
    assert f"SHADOWED={older / 'dango.exe'}".lower() in output.lower()
    assert f"FIRST={scripts}".lower() in output.lower()


def test_the_same_program_in_another_spelling_is_not_a_different_dango(tmp_path: Path) -> None:
    output, _, _ = _run(tmp_path, other=b"")

    assert "A different 'dango'" not in output
    assert "ASKED" not in output
    assert "RESULT=True" in output
