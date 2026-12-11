"""tests/unit/test_compatibility_md_windows.py

The COMPATIBILITY.md of a new project does not deny native Windows, which ``install.ps1``
installs on.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dango.cli.init import ProjectInitializer

pytestmark = pytest.mark.unit


def test_new_project_does_not_say_native_windows_is_unsupported(tmp_path: Path) -> None:
    ProjectInitializer(tmp_path)._create_compatibility_md()

    text = (tmp_path / "COMPATIBILITY.md").read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| Windows"))
    assert "not supported" not in text.lower()
    assert "WSL2 only" not in row
    assert "install.ps1" in row
    # the two commands that stop on native Windows are still named
    assert "dango deploy" in row and "dango remote push" in row and "WSL2" in row
