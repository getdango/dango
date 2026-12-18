"""tests/unit/test_restore_rename_guard.py

A server restore moves the old directory by rename only; if that fails, nothing changes.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from dango.platform.cloud import backup_restore as br
from tests.factories.backup_shell import STAT_SHIM

pytestmark = pytest.mark.unit

#: ``python3`` whose ``os.rename`` raises ``errno.<name>``, as the kernel does across mounts.
#: Only the isolated (``-I``) interpreter is affected; other uses run unchanged.
_FAILING_RENAME = """#!/bin/sh
[ "$1" = "-I" ] || exec {python} "$@"
prog="$3"
shift 3
exec {python} -I -c "import errno, os
def _fail(*_args):
    raise OSError(errno.{name}, os.strerror(errno.{name}))
os.rename = _fail
$prog" "$@"
"""
_FAILING_CP = "#!/bin/sh\necho 'cp: No space left on device' >&2\nexit 1\n"


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A project ``notebooks/``, a staged archive copy and an empty holding directory."""
    notebooks = tmp_path / "project" / "notebooks"
    (notebooks / "sub").mkdir(parents=True)
    (notebooks / "old.py").write_text("OLD\n")
    (notebooks / "sub" / "deep.py").write_text("DEEP\n")
    staged = tmp_path / "stage" / "notebooks"
    staged.mkdir(parents=True)
    (staged / "new.py").write_text("NEW\n")
    kept = tmp_path / "kept"
    kept.mkdir()
    return notebooks, staged, kept


def _restore(tmp_path: Path, **shims: str) -> subprocess.CompletedProcess[str]:
    """Run the generated step under dash; ``runuser`` is dropped (the test user owns the tree)."""
    shim = tmp_path / "shim"
    shim.mkdir(exist_ok=True)
    for name, body in {"stat": STAT_SHIM, **shims}.items():
        (shim / name).write_text(body)
        (shim / name).chmod(0o755)
    cmd = br.restore_backup_dir_cmd(
        str(tmp_path / "stage"), str(tmp_path / "project"), "notebooks", str(tmp_path / "kept")
    )
    return subprocess.run(
        ["dash", "-c", cmd.replace(br.AS_SERVICE_USER + " ", "")],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}"},
    )


def _failing_rename(name: str) -> str:
    return _FAILING_RENAME.format(python=shlex.quote(sys.executable), name=name)


def _inodes(root: Path) -> dict[str, int]:
    return {str(p.relative_to(root)): p.lstat().st_ino for p in [root, *root.rglob("*")]}


@pytest.mark.parametrize(
    ("error", "message"),
    [("EXDEV", "different filesystems or mounts"), ("EBUSY", "cannot rename")],
)
def test_a_rename_that_fails_changes_nothing(tmp_path: Path, error: str, message: str) -> None:
    notebooks, _staged, kept = _layout(tmp_path)
    before = _inodes(notebooks)
    result = _restore(tmp_path, python3=_failing_rename(error))
    assert result.returncode != 0
    assert message in result.stderr, result.stderr
    assert "Traceback" not in result.stderr
    assert _inodes(notebooks) == before
    assert list(kept.iterdir()) == []


def test_ordinary_restore_renames_the_old_directory(tmp_path: Path) -> None:
    notebooks, _staged, kept = _layout(tmp_path)
    before = _inodes(notebooks)
    result = _restore(tmp_path)
    assert result.returncode == 0, result.stderr
    assert _inodes(kept / "notebooks") == before  # the same files, not copies
    assert sorted(p.name for p in notebooks.iterdir()) == ["new.py"]


def test_failed_copy_renames_the_old_directory_back(tmp_path: Path) -> None:
    notebooks, _staged, kept = _layout(tmp_path)
    before = _inodes(notebooks)
    result = _restore(tmp_path, cp=_FAILING_CP)
    assert result.returncode != 0
    assert _inodes(notebooks) == before
    assert [p.name for p in kept.iterdir()] == ["notebooks.failed"]
