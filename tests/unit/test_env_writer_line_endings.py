"""tests/unit/test_env_writer_line_endings.py

`set_env_value` / `unset_env_value` write the project `.env` with LF line endings on every platform
(python-dotenv's own writer uses the platform's, CRLF on Windows), and otherwise replace the file
the way python-dotenv did: whole or not at all, mode kept, a new file owner-only, a link replaced.
"""

from __future__ import annotations

import errno
import fnmatch
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from dango.utils import project_env
from dango.utils.project_env import EnvFileError, set_env_value, unset_env_value

pytestmark = pytest.mark.unit

POSIX = os.name == "posix"  # Windows keeps only a read-only flag, not mode bits


def _env(tmp_path: Path, data: bytes | None) -> Path:
    path = tmp_path / "proj" / ".env"
    path.parent.mkdir()
    if data is not None:
        path.write_bytes(data)
    return path


def _others(path: Path) -> list[str]:
    return sorted(p.name for p in path.parent.iterdir() if p.name != path.name)


@pytest.mark.parametrize("data", [None, b"", b"A=1\n", b"A=1\r\nB=2\r\n", b"# c\r\n\r\nA=1"])
def test_set_writes_lf_only(tmp_path: Path, data: bytes | None) -> None:
    path = _env(tmp_path, data)
    set_env_value(path, "NEW", "x y")
    written = path.read_bytes()
    assert b"\r" not in written
    assert written.endswith(b"NEW='x y'\n")


def test_unset_writes_lf_only_and_says_what_it_removed(tmp_path: Path) -> None:
    path = _env(tmp_path, b"A=1\r\nGONE=2\r\nB=3\r\n")
    assert unset_env_value(path, "GONE") is True
    assert path.read_bytes() == b"A=1\nB=3\n"
    assert unset_env_value(path, "GONE") is False
    assert path.read_bytes() == b"A=1\nB=3\n"


def test_the_temporary_file_is_next_to_it_and_matches_the_ignore_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _env(tmp_path, b"A=1\n")
    sources: list[str] = []
    real = os.replace

    def replace(src: Any, dst: Any) -> None:
        sources.append(str(src))
        real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    set_env_value(path, "B", "2")
    assert len(sources) == 1
    assert Path(sources[0]).parent == path.parent
    assert fnmatch.fnmatch(Path(sources[0]).name, ".env*.tmp")


@pytest.mark.parametrize("action", ["set", "unset"])
def test_a_failed_write_leaves_the_file_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    path = _env(tmp_path, b"A=1\r\nB=2\r\n")
    before = path.read_bytes()

    def full(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(project_env.os, "fsync", full)
    with pytest.raises(EnvFileError, match="No space left") as info:
        if action == "set":
            set_env_value(path, "A", "changed")
        else:
            unset_env_value(path, "A")
    assert "Cannot write" in str(info.value)
    assert path.read_bytes() == before
    assert _others(path) == []


def test_an_interrupted_write_leaves_the_file_byte_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _env(tmp_path, b"A=1\n")
    before = path.read_bytes()

    def interrupted(_fd: int) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(project_env.os, "fsync", interrupted)
    with pytest.raises(KeyboardInterrupt):
        set_env_value(path, "A", "changed")
    assert path.read_bytes() == before
    assert _others(path) == []


def test_a_new_file_is_owner_only(tmp_path: Path) -> None:
    path = _env(tmp_path, None)
    set_env_value(path, "A", "1")
    assert path.read_bytes() == b"A='1'\n"
    if POSIX:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_an_existing_file_keeps_its_mode(tmp_path: Path, mode: int) -> None:
    path = _env(tmp_path, b"A=1\nB=2\n")
    path.chmod(mode)
    kept = stat.S_IMODE(path.stat().st_mode)  # what this platform keeps of it
    set_env_value(path, "A", "2")
    assert stat.S_IMODE(path.stat().st_mode) == kept
    unset_env_value(path, "B")
    assert stat.S_IMODE(path.stat().st_mode) == kept
    assert path.read_bytes() == b"A='2'\n"
    if POSIX:
        assert kept == mode


def test_a_symlink_is_replaced_and_its_target_left_alone(tmp_path: Path) -> None:
    """As python-dotenv's default (follow_symlinks=False): the link's target is not written."""
    real = tmp_path / "elsewhere.env"
    real.write_bytes(b"A=1\n")
    path = _env(tmp_path, None)
    path.symlink_to(real)
    set_env_value(path, "B", "2")
    assert not path.is_symlink()
    assert path.read_bytes() == b"A=1\nB='2'\n"
    assert real.read_bytes() == b"A=1\n"
    if POSIX:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_lf_even_where_text_mode_would_write_crlf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Emulates Windows text mode: a text file opened without newline= writes CRLF."""
    real = os.fdopen

    def windows_fdopen(fd: int, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "b" not in mode and kwargs.get("newline") is None:
            kwargs["newline"] = "\r\n"
        return real(fd, mode, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", windows_fdopen)
    path = _env(tmp_path, b"A=1\nB=2\n")
    set_env_value(path, "C", "3")
    assert path.read_bytes() == b"A=1\nB=2\nC='3'\n"
    unset_env_value(path, "A")
    assert path.read_bytes() == b"B=2\nC='3'\n"


def _windows_file_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Emulate Windows: a read-only file can be neither replaced nor deleted (WinError 5)."""
    real_replace, real_unlink = os.replace, os.unlink

    def read_only(path: Any) -> bool:
        return os.path.exists(path) and not os.stat(path).st_mode & stat.S_IWRITE

    def replace(src: Any, dst: Any) -> None:
        if read_only(dst):
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real_replace(src, dst)

    def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        if read_only(path):
            raise PermissionError(errno.EACCES, "Access is denied", str(path))
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "unlink", unlink)


@pytest.mark.parametrize("action", ["set", "unset"])
def test_a_read_only_env_on_windows_leaves_no_copy_of_the_new_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    path = _env(tmp_path, b"A=1\nTOKEN=old\n")
    before = path.read_bytes()
    path.chmod(stat.S_IREAD)
    _windows_file_rules(monkeypatch)
    try:
        with pytest.raises(EnvFileError, match="Access is denied") as info:
            if action == "set":
                set_env_value(path, "TOKEN", "new-secret-value")
            else:
                unset_env_value(path, "TOKEN")
        assert "Cannot write" in str(info.value)
        assert _others(path) == []  # the temporary copy holding the new text is gone
        assert path.read_bytes() == before
    finally:
        path.chmod(stat.S_IREAD | stat.S_IWRITE)
