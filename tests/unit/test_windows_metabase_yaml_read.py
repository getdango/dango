"""tests/unit/test_windows_metabase_yaml_read.py

`dango upgrade` and the restore safety backup read metabase.yml on Windows, without links and without the password.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.cli.commands.local_backup import _create_safety_backup
from dango.cli.main import cli
from dango.platform.cloud import backup
from dango.utils.link_safe_read import is_link, read_text_refusing_links

pytestmark = pytest.mark.unit

#: ``os`` names Windows does not have. Removing them reproduces the platform elsewhere.
_ABSENT_ON_WINDOWS = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_NOCTTY")
_PASSWORD = "s3cret-pw"
_CONFIG = f"url: http://localhost:3000\nadmin:\n  email: a@example.com\n  password: {_PASSWORD}\n"
_SANITIZED = "url: http://localhost:3000\nadmin:\n  email: a@example.com\n"


@pytest.fixture
def windows() -> Iterator[None]:
    """Run ``cloud.backup`` as on Windows. A no-op on a real Windows machine."""
    if sys.platform == "win32":
        yield
        return
    with pytest.MonkeyPatch.context() as patched:
        for name in _ABSENT_ON_WINDOWS:
            patched.delattr(os, name, raising=False)
        patched.setattr(backup, "sys", SimpleNamespace(platform="win32"), raising=False)
        yield


def _project(root: Path, content: str = _CONFIG) -> Path:
    dango = root / ".dango"
    dango.mkdir(parents=True)
    (dango / "project.yml").write_text("project:\n  name: test\n", encoding="utf-8")
    (dango / "metabase.yml").write_text(content, encoding="utf-8")
    return root


def _link_dir(target: Path, link: Path) -> None:
    """A directory link: a junction on Windows (needs no privilege), a symlink elsewhere."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def test_upgrade_copies_the_sanitized_metabase_config(tmp_path: Path, windows: None) -> None:
    project = _project(tmp_path)
    fake = MagicMock()
    fake.run.return_value = MagicMock(returncode=0, stderr="")
    fake.CalledProcessError = subprocess.CalledProcessError
    fake.TimeoutExpired = subprocess.TimeoutExpired
    with (
        patch("dango.cli.utils.find_project_root", return_value=project),
        patch("dango.cli.commands.upgrade.subprocess", fake),
        patch("dango.migrations.apply_all_pending", return_value={}),
        patch("dango.__version__", "0.1.0"),
    ):
        result = CliRunner().invoke(cli, ["upgrade", "--version", "2.0.0", "--yes"])

    assert result.exit_code == 0, (result.output, result.exception)
    (copy,) = (project / ".dango" / "backups").glob("pre-upgrade-*")
    assert (copy / "metabase.yml").read_text(encoding="utf-8") == _SANITIZED


def test_restore_safety_backup_holds_the_sanitized_metabase_config(
    tmp_path: Path, windows: None
) -> None:
    archive = _create_safety_backup(_project(tmp_path))

    assert archive is not None
    with tarfile.open(archive, "r:gz") as tf:
        member = tf.extractfile(".dango/metabase.yml")
        assert member is not None
        assert member.read().decode("utf-8") == _SANITIZED


def test_crlf_config_is_sanitized_the_same(tmp_path: Path, windows: None) -> None:
    source = _project(tmp_path) / ".dango" / "metabase.yml"
    source.write_bytes(_CONFIG.replace("\n", "\r\n").encode("utf-8"))

    assert backup._sanitized_metabase_yaml(source) == _SANITIZED


def test_a_symlinked_config_is_refused(tmp_path: Path, windows: None) -> None:
    project = _project(tmp_path / "project")
    source = project / ".dango" / "metabase.yml"
    outside = tmp_path / "outside.yml"
    outside.write_text(_CONFIG, encoding="utf-8")
    source.unlink()
    source.symlink_to(outside)

    with pytest.raises(ValueError, match="invalid Metabase config"):
        backup._sanitized_metabase_yaml(source)


def test_a_linked_dango_directory_is_refused(tmp_path: Path, windows: None) -> None:
    outside = _project(tmp_path / "outside")
    project = tmp_path / "project"
    project.mkdir()
    _link_dir(outside / ".dango", project / ".dango")

    with pytest.raises(ValueError, match="invalid Metabase config"):
        backup._sanitized_metabase_yaml(project / ".dango" / "metabase.yml")


def test_a_hard_linked_config_is_refused(tmp_path: Path, windows: None) -> None:
    source = _project(tmp_path) / ".dango" / "metabase.yml"
    os.link(source, tmp_path / "second-name.yml")

    with pytest.raises(ValueError, match="invalid Metabase config"):
        backup._sanitized_metabase_yaml(source)


def test_an_oversized_config_is_refused(tmp_path: Path, windows: None) -> None:
    source = _project(tmp_path) / ".dango" / "metabase.yml"
    source.write_bytes(b"#" * (backup.METABASE_CONFIG_MAX_BYTES + 1))

    with pytest.raises(ValueError, match="reasonable size"):
        backup._sanitized_metabase_yaml(source)


def test_a_directory_in_place_of_the_config_is_refused(tmp_path: Path, windows: None) -> None:
    source = _project(tmp_path) / ".dango" / "metabase.yml"
    source.unlink()
    source.mkdir()

    with pytest.raises(ValueError, match="invalid Metabase config"):
        backup._sanitized_metabase_yaml(source)


def test_a_missing_config_is_refused(tmp_path: Path, windows: None) -> None:
    source = _project(tmp_path) / ".dango" / "metabase.yml"
    source.unlink()

    with pytest.raises(ValueError, match="invalid Metabase config"):
        backup._sanitized_metabase_yaml(source)


def test_a_config_swapped_before_it_is_opened_is_refused(tmp_path: Path, windows: None) -> None:
    source = _project(tmp_path) / ".dango" / "metabase.yml"
    other = tmp_path / "other.yml"
    other.write_text("url: http://elsewhere\n", encoding="utf-8")
    real_open = os.open

    def swapped_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.path.basename(path) == "metabase.yml":
            return real_open(other, flags, *args, **kwargs)
        return real_open(path, flags, *args, **kwargs)

    with patch.object(os, "open", swapped_open):
        with pytest.raises(ValueError, match="invalid Metabase config"):
            backup._sanitized_metabase_yaml(source)


@pytest.mark.parametrize(
    ("mode", "attributes", "tag", "expected"),
    [
        (stat.S_IFREG, 0, 0, False),
        (stat.S_IFLNK, 0, 0, True),
        (stat.S_IFDIR, 0x400, 0xA0000003, True),  # junction
        (stat.S_IFREG, 0x400, 0xA000000C, True),  # symbolic link
        (stat.S_IFREG, 0x400, 0, True),  # reparse point of unknown kind
        (stat.S_IFREG, 0x400, 0x9000001A, False),  # cloud-sync placeholder
    ],
)
def test_which_reparse_points_count_as_links(
    mode: int, attributes: int, tag: int, expected: bool
) -> None:
    info: Any = SimpleNamespace(st_mode=mode, st_file_attributes=attributes, st_reparse_tag=tag)

    assert is_link(info) is expected


def test_the_whole_file_is_read_past_a_control_z(tmp_path: Path) -> None:
    """Windows text mode would stop at Ctrl-Z; the sanitiser must see the whole file."""
    source = tmp_path / "file.txt"
    source.write_bytes(b"before\x1aafter")

    assert read_text_refusing_links(source, 100) == "before\x1aafter"
