"""tests/unit/test_atomic_files.py

The shared atomic writer replaces a file whole or not at all, keeps its mode, and leaves no temporary file behind.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from dango.utils.atomic_files import (
    DiskFullError,
    is_blank_file,
    write_bytes_atomic,
    write_text_atomic,
)

pytestmark = pytest.mark.unit


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def test_replaces_the_content_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    target = tmp_path / "schema.yml"
    target.write_text("old\n", encoding="utf-8")

    write_text_atomic(target, "new é\nline\n")

    assert target.read_bytes() == "new é\nline\n".encode()  # UTF-8, LF kept on every platform
    assert _names(tmp_path) == ["schema.yml"]


def test_creates_a_missing_file_with_the_mode_open_would_give(tmp_path: Path) -> None:
    reference = tmp_path / "reference.txt"
    with open(reference, "w", encoding="utf-8") as handle:
        handle.write("x")

    write_bytes_atomic(tmp_path / "new.json", b"[]")

    assert (tmp_path / "new.json").read_bytes() == b"[]"
    assert stat.S_IMODE((tmp_path / "new.json").stat().st_mode) == stat.S_IMODE(
        reference.stat().st_mode
    )


def test_keeps_the_mode_of_an_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "secrets.toml"
    target.write_text("a = 1\n", encoding="utf-8")
    os.chmod(target, 0o640)
    mode = stat.S_IMODE(target.stat().st_mode)  # what this platform keeps of 0o640

    write_text_atomic(target, "a = 2\n")

    assert stat.S_IMODE(target.stat().st_mode) == mode


def test_writes_through_a_symlink_and_keeps_the_link(tmp_path: Path) -> None:
    real = tmp_path / "real.yml"
    real.write_text("old\n", encoding="utf-8")
    link = tmp_path / "link.yml"
    os.symlink(real, link)

    write_text_atomic(link, "new\n")

    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == "new\n"


def test_a_read_only_file_is_not_replaced(tmp_path: Path) -> None:
    target = tmp_path / "locked.yml"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)
    try:
        with pytest.raises(PermissionError):
            write_text_atomic(target, "new\n")
        assert target.read_text(encoding="utf-8") == "old\n"
        assert _names(tmp_path) == ["locked.yml"]
    finally:
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE)


def test_allow_read_only_replaces_a_read_only_file(tmp_path: Path) -> None:
    target = tmp_path / "sources.yml"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)
    try:
        write_text_atomic(target, "new\n", allow_read_only=True)
        assert target.read_text(encoding="utf-8") == "new\n"
        assert os.access(target, os.W_OK)  # left writable by its owner, as the loader always did
        assert _names(tmp_path) == ["sources.yml"]
    finally:
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.parametrize("failure", [OSError(errno.EIO, "I/O error"), KeyboardInterrupt()])
def test_a_failed_write_keeps_the_old_file(tmp_path: Path, failure: BaseException) -> None:
    target = tmp_path / "history.json"
    target.write_text("[1]", encoding="utf-8")

    with patch("os.fsync", side_effect=failure), pytest.raises(type(failure)):
        write_text_atomic(target, "[1, 2]")

    assert target.read_text(encoding="utf-8") == "[1]"
    assert _names(tmp_path) == ["history.json"]


def test_a_failed_replace_keeps_the_old_file(tmp_path: Path) -> None:
    target = tmp_path / "status.json"
    target.write_text("{}", encoding="utf-8")

    # As on Windows when another program holds the file open
    with patch("os.replace", side_effect=PermissionError(errno.EACCES, "in use")):
        with pytest.raises(PermissionError):
            write_text_atomic(target, '{"a": 1}')

    assert target.read_text(encoding="utf-8") == "{}"
    assert _names(tmp_path) == ["status.json"]


def test_a_full_disk_is_reported_in_plain_words(tmp_path: Path) -> None:
    target = tmp_path / "schema.yml"
    target.write_text("old\n", encoding="utf-8")

    with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "No space left on device")):
        with pytest.raises(DiskFullError) as caught:
            write_text_atomic(target, "new\n")

    assert isinstance(caught.value, OSError)
    assert caught.value.errno == errno.ENOSPC
    text = str(caught.value)
    assert "not enough free disk space" in text
    assert str(target) in text
    assert "unchanged" in text
    assert target.read_text(encoding="utf-8") == "old\n"
    assert _names(tmp_path) == ["schema.yml"]


def test_a_missing_folder_raises_and_creates_nothing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        write_text_atomic(tmp_path / "missing" / "file.yml", "x")
    assert _names(tmp_path) == []


def test_is_blank_file(tmp_path: Path) -> None:
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "spaces").write_bytes(b" \n\t\r\n")
    (tmp_path / "text").write_bytes(b"-- x\n")
    (tmp_path / "folder").mkdir()

    assert is_blank_file(tmp_path / "empty")
    assert is_blank_file(tmp_path / "spaces")
    assert not is_blank_file(tmp_path / "text")
    assert not is_blank_file(tmp_path / "folder")
    assert not is_blank_file(tmp_path / "missing")
