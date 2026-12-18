"""tests/unit/test_notebook_create_windows_links.py

A new notebook is never created through a link at its name, also where a create follows links.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from dango.notebooks.safe_files import copy_regular_file
from dango.utils.dango_db import connect
from dango.web.routes.notebooks import _create_notebook_blocking

pytestmark = pytest.mark.unit


@pytest.fixture
def windows_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Open files the way Windows does: no O_NOFOLLOW, and a create follows a link at the name.

    On Windows ``os.open(path, O_CREAT | O_EXCL)`` on a link whose target does not exist
    creates the target (seen on windows-latest). On macOS and Linux O_EXCL refuses any link,
    so this emulation is what lets the check run there.
    """
    real_open = os.open
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)

    def open_like_windows(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if flags & os.O_CREAT:
            path = os.path.realpath(path)
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", open_like_windows)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "notebooks").mkdir()
    with connect(tmp_path):
        pass
    return tmp_path


def test_copy_refuses_a_dangling_link_at_the_destination(
    tmp_path: Path, windows_open: None
) -> None:
    src = tmp_path / "src.py"
    src.write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    (tmp_path / "nb").mkdir()
    os.symlink(outside, tmp_path / "nb" / "plant.py")
    with pytest.raises(FileExistsError):
        copy_regular_file(src, tmp_path / "nb" / "plant.py", dst_root=tmp_path / "nb")
    assert not outside.exists()
    assert os.path.islink(tmp_path / "nb" / "plant.py")


def test_new_notebook_through_a_dangling_link_writes_nothing_outside(
    project: Path, windows_open: None
) -> None:
    outside = project / "scripts_target.py"
    os.symlink(outside, project / "notebooks" / "plant.py")
    with pytest.raises(FileExistsError):
        _create_notebook_blocking(project, "plant", "blank", "a@b.c")
    assert not outside.exists()
    assert os.path.islink(project / "notebooks" / "plant.py")


def test_a_normal_new_notebook_is_still_created(project: Path, windows_open: None) -> None:
    _create_notebook_blocking(project, "fresh", "blank", "a@b.c")
    target = project / "notebooks" / "fresh.py"
    assert target.is_file() and not target.is_symlink()
    assert "marimo" in target.read_text(encoding="utf-8")
