"""tests/unit/test_dbt_profile_write.py

dbt/profiles.yml as Dango recreates it: the same bytes `dango init` writes, written in one step, never over an existing file or link.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from dango.cli.init import ProjectInitializer

pytestmark = pytest.mark.unit

PROFILES = Path("dbt") / "profiles.yml"


@pytest.mark.parametrize("name", ["shop", "My Shop 2024", "2go", "café-data", "a.b c"])
def test_recreated_file_equals_what_init_writes(tmp_path: Path, name: str) -> None:
    from dango.transformation.dbt_profile import ensure_profiles_yml

    root = tmp_path / "p"
    (root / "dbt" / "macros").mkdir(parents=True)
    init = ProjectInitializer(root)
    init._create_dbt_project(SimpleNamespace(project=SimpleNamespace(name=name)))
    written = (root / PROFILES).read_bytes()
    (root / PROFILES).unlink()
    assert ensure_profiles_yml(root) is True
    assert (root / PROFILES).read_bytes() == written
    assert ensure_profiles_yml(root) is False  # never twice, never over a file
    text = written.decode("utf-8")
    assert "path: ../data/warehouse.duckdb" in text
    assert "extensions" not in text and "httpfs" not in text and "\r" not in text


@pytest.mark.skipif(os.name == "nt", reason="Windows always renames (never over a file)")
def test_no_hard_links_falls_back_to_a_rename(tmp_path: Path) -> None:
    from dango.transformation import dbt_profile

    folder = tmp_path / "dbt"
    folder.mkdir()
    target = folder / "profiles.yml"

    def no_links(src: Any, dst: Any) -> None:
        raise OSError(errno.EPERM, "Operation not permitted")

    with patch.object(dbt_profile.os, "link", no_links):
        assert dbt_profile._create_new(target, "x: 1\n") is True
    assert target.read_bytes() == b"x: 1\n"
    assert [p.name for p in folder.iterdir()] == ["profiles.yml"]


def test_an_existing_file_or_link_is_never_replaced(tmp_path: Path) -> None:
    from dango.transformation import dbt_profile

    folder = tmp_path / "dbt"
    folder.mkdir()
    target = folder / "profiles.yml"
    target.write_text("mine\n", encoding="utf-8")
    assert dbt_profile._create_new(target, "new\n") is False
    assert target.read_text(encoding="utf-8") == "mine\n"
    if os.name != "nt":
        target.unlink()
        target.symlink_to(folder / "nowhere.yml")
        assert dbt_profile._create_new(target, "new\n") is False
        assert target.is_symlink() and not (folder / "nowhere.yml").exists()
    assert sorted(p.name for p in folder.iterdir()) == ["profiles.yml"]


def test_a_file_that_appears_during_the_write_is_kept(tmp_path: Path) -> None:
    from dango.transformation import dbt_profile

    folder = tmp_path / "dbt"
    folder.mkdir()
    target = folder / "profiles.yml"
    real_place = dbt_profile._place

    def someone_else_first(src: Path, dst: Path) -> bool:
        dst.write_text("theirs\n", encoding="utf-8")
        return real_place(src, dst)

    with patch.object(dbt_profile, "_place", someone_else_first):
        assert dbt_profile._create_new(target, "mine\n") is False
    assert target.read_text(encoding="utf-8") == "theirs\n"
    assert [p.name for p in folder.iterdir()] == ["profiles.yml"]


def test_a_failed_write_leaves_no_file_and_no_temporary(tmp_path: Path) -> None:
    from dango.transformation import dbt_profile

    folder = tmp_path / "dbt"
    folder.mkdir()
    target = folder / "profiles.yml"

    def broken(src: Any, dst: Any) -> None:
        raise OSError(errno.EIO, "I/O error")

    with patch.object(dbt_profile, "_place", broken), pytest.raises(OSError):
        dbt_profile._create_new(target, "x: 1\n")
    assert list(folder.iterdir()) == []
