"""tests/unit/test_remote_module_import_order.py

Every ``remote_*`` command module registers on the ``remote`` group and ``remote`` imports them
all, so each must be importable first in a fresh interpreter (no circular-import failure).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_COMMANDS = Path(__file__).resolve().parents[2] / "dango" / "cli" / "commands"
_MODULES = sorted(p.stem for p in _COMMANDS.glob("remote*.py"))


@pytest.mark.unit
@pytest.mark.parametrize("module", _MODULES)
def test_module_imports_first(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", f"import dango.cli.commands.{module}"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-800:]
