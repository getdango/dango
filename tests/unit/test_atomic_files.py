"""tests/unit/test_atomic_files.py

The shared atomic writer replaces a file whole or not at all, keeps its mode, and leaves no temporary file behind.
"""

from __future__ import annotations

import errno
import fnmatch
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from dango.utils import atomic_files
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


class _ReplaceFailsAtFirst:
    """``os.replace`` that fails like a held file on Windows *failures* times, then works."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0
        self._real = os.replace

    def __call__(self, src: Any, dst: Any) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise PermissionError(errno.EACCES, "The file is being used by another process")
        self._real(src, dst)


def _as_windows(
    monkeypatch: pytest.MonkeyPatch, failures: int
) -> tuple[_ReplaceFailsAtFirst, list]:
    replace = _ReplaceFailsAtFirst(failures)
    waits: list[float] = []
    monkeypatch.setattr(atomic_files, "_IS_WINDOWS", True)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(atomic_files.time, "sleep", waits.append)
    return replace, waits


def test_windows_tries_again_while_another_program_holds_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "history.json"
    target.write_text("[1]", encoding="utf-8")
    replace, waits = _as_windows(monkeypatch, failures=2)

    write_text_atomic(target, "[1, 2]")

    assert target.read_text(encoding="utf-8") == "[1, 2]"
    assert replace.calls == 3
    assert waits == [0.05, 0.1]
    assert _names(tmp_path) == ["history.json"]


def test_windows_gives_up_after_a_short_time_and_keeps_the_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "history.json"
    target.write_text("[1]", encoding="utf-8")
    replace, waits = _as_windows(monkeypatch, failures=1000)

    with pytest.raises(PermissionError):
        write_text_atomic(target, "[1, 2]")

    assert replace.calls == 5
    assert sum(waits) < 1
    assert target.read_text(encoding="utf-8") == "[1]"
    assert _names(tmp_path) == ["history.json"]


def test_other_platforms_do_not_try_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "history.json"
    target.write_text("[1]", encoding="utf-8")
    replace, waits = _as_windows(monkeypatch, failures=1)
    monkeypatch.setattr(atomic_files, "_IS_WINDOWS", False)

    with pytest.raises(PermissionError):
        write_text_atomic(target, "[1, 2]")

    assert (replace.calls, waits) == (1, [])
    assert target.read_text(encoding="utf-8") == "[1]"


def test_the_mode_is_set_before_any_content_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / ".env"
    target.write_text("OLD=1\n", encoding="utf-8")
    os.chmod(target, 0o600)
    mode = stat.S_IMODE(target.stat().st_mode)  # what this platform keeps of 0o600
    seen: list[int] = []
    real_open = open

    class _Watched:
        def __init__(self, handle: Any, path: Path) -> None:
            self._handle, self._path = handle, path

        def write(self, data: Any) -> int:
            seen.append(stat.S_IMODE(os.stat(self._path).st_mode))
            return int(self._handle.write(data))

        def __getattr__(self, name: str) -> Any:
            return getattr(self._handle, name)

        def __enter__(self) -> _Watched:
            return self

        def __exit__(self, *exc: object) -> None:
            self._handle.close()

    def watched_open(path: Any, *args: Any, **kwargs: Any) -> Any:
        return _Watched(real_open(path, *args, **kwargs), Path(path))

    monkeypatch.setattr(atomic_files, "open", watched_open, raising=False)
    write_text_atomic(target, "SECRET=2\n")

    assert seen == [mode]  # the secret never sits in a file with a wider mode
    assert target.read_text(encoding="utf-8") == "SECRET=2\n"


def test_the_temporary_name_matches_the_gitignore_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / ".env"
    target.write_text("A=1\n", encoding="utf-8")
    sources: list[Path] = []
    real_replace = os.replace

    def recording_replace(src: Any, dst: Any) -> None:
        sources.append(Path(src))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", recording_replace)
    write_text_atomic(target, "A=2\n")

    [temporary] = sources
    assert temporary.parent == tmp_path
    assert fnmatch.fnmatchcase(temporary.name, ".env*.tmp")
    assert fnmatch.fnmatchcase(temporary.name, ".env.*.tmp")


# --- allow_read_only on Windows: os.replace cannot replace a file marked read-only -------------


def _windows_replace(monkeypatch: pytest.MonkeyPatch, *, held_open: bool = False) -> list[str]:
    """Emulate Windows: os.replace refuses a read-only target (WinError 5), or a held-open one."""
    real = os.replace
    seen: list[str] = []
    monkeypatch.setattr(atomic_files, "_IS_WINDOWS", True)
    monkeypatch.setattr(atomic_files.time, "sleep", lambda _s: None)

    def replace(src: Any, dst: Any) -> None:
        writable = bool(stat.S_IMODE(os.stat(dst).st_mode) & stat.S_IWRITE)
        seen.append("writable" if writable else "read-only")
        if held_open or not writable:
            raise PermissionError(errno.EACCES, "Access is denied", str(dst))
        real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    return seen


def test_windows_allow_read_only_clears_the_flag_just_for_the_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sources.yml"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)
    seen = _windows_replace(monkeypatch)
    try:
        write_text_atomic(target, "new\n", allow_read_only=True)
        assert seen == ["writable"]
        assert target.read_text(encoding="utf-8") == "new\n"
        assert stat.S_IMODE(target.stat().st_mode) & stat.S_IWRITE  # writable, as documented
        assert _names(tmp_path) == ["sources.yml"]
    finally:
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE)


def test_windows_failed_swap_puts_the_read_only_flag_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sources.yml"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)
    before = stat.S_IMODE(target.stat().st_mode)
    seen = _windows_replace(monkeypatch, held_open=True)
    try:
        with pytest.raises(PermissionError):
            write_text_atomic(target, "new\n", allow_read_only=True)
        assert seen and set(seen) == {"writable"}  # every try saw the flag cleared
        assert target.read_text(encoding="utf-8") == "old\n"
        assert stat.S_IMODE(target.stat().st_mode) == before
        assert _names(tmp_path) == ["sources.yml"]
    finally:
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.parametrize("allow_read_only", [True, False])
def test_windows_a_writable_target_is_never_chmodded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allow_read_only: bool
) -> None:
    target = tmp_path / "sources.yml"
    target.write_text("old\n", encoding="utf-8")
    _windows_replace(monkeypatch)
    real_chmod = os.chmod
    chmodded: list[str] = []

    def chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
        chmodded.append(Path(path).name)
        real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    write_text_atomic(target, "new\n", allow_read_only=allow_read_only)
    assert "sources.yml" not in chmodded  # only the temporary file's mode is set
    assert target.read_text(encoding="utf-8") == "new\n"


def test_windows_read_only_without_allow_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "locked.yml"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, stat.S_IREAD)
    seen = _windows_replace(monkeypatch)
    try:
        with pytest.raises(PermissionError):
            write_text_atomic(target, "new\n")
        assert seen == []
        assert stat.S_IMODE(target.stat().st_mode) & stat.S_IWRITE == 0
        assert target.read_text(encoding="utf-8") == "old\n"
        assert _names(tmp_path) == ["locked.yml"]
    finally:
        os.chmod(target, stat.S_IREAD | stat.S_IWRITE)
