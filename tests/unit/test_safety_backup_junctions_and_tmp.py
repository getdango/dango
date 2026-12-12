"""tests/unit/test_safety_backup_junctions_and_tmp.py

What backups leave out: a Windows folder junction inside a backed-up folder (its target is somewhere
else on the disk, like a symlink's), and the ``.restore-tmp`` file a killed restore leaves behind.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.unit

#: ``IO_REPARSE_TAG_MOUNT_POINT``: the reparse tag of a folder junction (and of a mounted volume).
_JUNCTION_TAG = 0xA0000003


def _plain(text: str) -> str:
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", text).split())


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    """``project/data`` with a file, and an unrelated folder ``elsewhere`` outside it."""
    data = tmp_path / "project" / "data"
    (data / "uploads").mkdir(parents=True)
    (data / "uploads" / "mine.csv").write_text("a\n1\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "private.txt").write_text("not part of the project", encoding="utf-8")
    return data, elsewhere


def _archived(tmp_path: Path, data: Path) -> list[str]:
    from dango.cli.commands.local_backup_files import add_tree

    archive = tmp_path / "out.tar.gz"
    with tarfile.open(archive, mode="w:gz", dereference=True) as tf:
        add_tree(tf, data, "data")
    with tarfile.open(archive) as tf:
        return sorted(tf.getnames())


# --- C09: Windows folder junctions -------------------------------------------------------------


def test_a_directory_with_the_junction_reparse_tag_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Any platform: a folder whose lstat carries the junction tag is treated like a link.

    ``Path.is_symlink()`` is False for a junction, and ``os.walk`` goes into it, so before the fix
    the safety backup copied files from wherever the junction pointed.
    """
    data, _ = _tree(tmp_path)
    linked = data / "linked"
    (linked / "deep").mkdir(parents=True)
    (linked / "deep" / "outside.txt").write_text("outside", encoding="utf-8")
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        info = real_lstat(path, *args, **kwargs)
        if Path(path) == linked:
            return SimpleNamespace(
                st_mode=info.st_mode, st_reparse_tag=_JUNCTION_TAG, st_file_attributes=0x410
            )
        return info

    monkeypatch.setattr(os, "lstat", lstat)
    names = _archived(tmp_path, data)
    assert names == ["data", "data/uploads", "data/uploads/mine.csv"], names
    assert "Not in safety backup (link): data/linked" in _plain(capsys.readouterr().out)


def test_a_cloud_placeholder_directory_is_still_backed_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other reparse points (OneDrive placeholders) are ordinary folders: still in the backup."""
    data, _ = _tree(tmp_path)
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        info = real_lstat(path, *args, **kwargs)
        if Path(path) == data / "uploads":
            # IO_REPARSE_TAG_CLOUD_6
            return SimpleNamespace(st_mode=info.st_mode, st_reparse_tag=0x9000601A)
        return info

    monkeypatch.setattr(os, "lstat", lstat)
    assert _archived(tmp_path, data) == ["data", "data/uploads", "data/uploads/mine.csv"]


def test_is_link_or_junction_reads_the_mode_and_the_tag() -> None:
    from dango.cli.commands.local_backup_files import is_link_or_junction

    directory = stat.S_IFDIR | 0o755
    assert is_link_or_junction(SimpleNamespace(st_mode=stat.S_IFLNK | 0o777))
    assert is_link_or_junction(SimpleNamespace(st_mode=directory, st_reparse_tag=_JUNCTION_TAG))
    assert not is_link_or_junction(SimpleNamespace(st_mode=directory))  # POSIX: no tag at all
    assert not is_link_or_junction(SimpleNamespace(st_mode=directory, st_reparse_tag=0))
    assert not is_link_or_junction(SimpleNamespace(st_mode=directory, st_reparse_tag=0x9000601A))


@pytest.mark.skipif(sys.platform != "win32", reason="folder junctions exist only on Windows")
def test_a_real_junction_is_left_out_on_windows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data, elsewhere = _tree(tmp_path)
    junction = data / "linked"
    # mklink is a cmd built-in; /J makes a junction (no privilege needed, unlike a symlink).
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(elsewhere)], check=True)
    assert (junction / "private.txt").is_file() and not junction.is_symlink()
    names = _archived(tmp_path, data)
    assert not any("private.txt" in n or "linked" in n for n in names), names
    assert "Not in safety backup (link): data/linked" in _plain(capsys.readouterr().out)
    assert (elsewhere / "private.txt").is_file()  # the target is only read, never changed


# --- N6: a killed restore's temporary file ---------------------------------------------------


@pytest.mark.parametrize("name", ["warehouse.duckdb.restore-tmp", "orders.csv.restore-tmp"])
def test_restore_tmp_names_are_excluded(name: str) -> None:
    from dango.platform.cloud.backup_restore import is_backup_excluded

    assert is_backup_excluded(name)
    assert not is_backup_excluded(name.removesuffix(".restore-tmp"))


def test_the_local_safety_backup_leaves_out_a_restore_tmp_file(tmp_path: Path) -> None:
    from dango.cli.commands.local_backup import _create_safety_backup

    project = tmp_path / "project"
    (project / "data").mkdir(parents=True)
    (project / "data" / "warehouse.duckdb.restore-tmp").write_bytes(b"\0" * 64)
    (project / "data" / "keep.csv").write_text("a\n", encoding="utf-8")
    safety = _create_safety_backup(project)
    assert safety is not None
    with tarfile.open(safety) as tf:
        names = tf.getnames()
    assert "data/keep.csv" in names
    assert not [n for n in names if n.endswith(".restore-tmp")], names


def test_the_server_backup_prune_step_removes_a_restore_tmp_file(tmp_path: Path) -> None:
    from dango.platform.cloud.backup_restore import prune_backup_staging_cmd

    staging = tmp_path / "staging"
    (staging / "data").mkdir(parents=True)
    (staging / "data" / "warehouse.duckdb.restore-tmp").write_bytes(b"\0" * 64)
    (staging / "data" / "keep.csv").write_text("a\n", encoding="utf-8")
    subprocess.run(["bash", "-c", prune_backup_staging_cmd(str(staging))], check=True)
    assert sorted(p.name for p in (staging / "data").iterdir()) == ["keep.csv"]
