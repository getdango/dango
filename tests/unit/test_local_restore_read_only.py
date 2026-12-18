"""tests/unit/test_local_restore_read_only.py

A local restore replaces read-only files on Windows without changing anything but the file it writes.
"""

from __future__ import annotations

import io
import os
import re
import stat
import subprocess
import tarfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

pytestmark = pytest.mark.unit

_FILE = "data/uploads/orders.csv"
_LATER = "scripts/later.py"
_HELPERS = "dango.cli.commands.local_backup_files"


@pytest.fixture(autouse=True)
def _own_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    yield
    # Leave nothing read-only behind for the temporary directory cleanup.
    for dirpath, dirs, files in os.walk(tmp_path):
        for name in dirs + files:
            path = Path(dirpath) / name
            if not path.is_symlink():
                os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | stat.S_IWUSR)


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / ".dango").mkdir(parents=True)
    return project


def _archive(tmp_path: Path, members: dict[str, bytes]) -> Path:
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(f"backup-1/{name}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return archive


def _restore(project: Path, archive: Path) -> Any:
    from dango.cli.commands.local_backup import backup_group

    with patch("dango.cli.commands.local_backup.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


def _words(output: str) -> str:
    """Output without colour codes, with every run of white space as one space."""
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", output).split())


def _file(path: Path, data: bytes, *, read_only: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if read_only:
        os.chmod(path, stat.S_IREAD)
    return path


def _is_read_only(path: Path) -> bool:
    return not os.lstat(path).st_mode & stat.S_IWUSR


def _no_temporary_files(project: Path) -> None:
    assert not list(project.rglob("*.restore-tmp"))


# --- the real file system: on Windows os.replace refuses a read-only destination ----------------


@pytest.mark.parametrize("name", [_FILE, "custom_sources/mine/.git/objects/ab/cdef0123"])
def test_a_read_only_file_is_replaced(tmp_path: Path, name: str) -> None:
    project = _project(tmp_path)
    dest = _file(project / name, b"live", read_only=True)
    neighbour = _file(dest.with_name("neighbour"), b"keep", read_only=True)
    result = _restore(project, _archive(tmp_path, {name: b"archive", _LATER: b"later"}))
    assert result.exit_code == 0 and "Restore complete" in result.output, result.output
    assert dest.read_bytes() == b"archive"
    assert (project / _LATER).read_bytes() == b"later"
    assert neighbour.read_bytes() == b"keep" and _is_read_only(neighbour)
    _no_temporary_files(project)


def _git(repo: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}
    config = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    # No background maintenance: it creates and removes files under .git while the test reads it.
    config += ["-c", "maintenance.auto=false", "-c", "gc.auto=0"]
    subprocess.run(
        ["git", *config, *args], cwd=repo, env=env, check=True, capture_output=True, timeout=60
    )


def test_a_git_repository_inside_custom_sources_restores_and_restores_back(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    repo = project / "custom_sources" / "mine"
    code = _file(repo / "__init__.py", b"VALUE = 1\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "__init__.py")
    _git(repo, "commit", "-q", "-m", "one")
    objects = [p for p in (repo / ".git" / "objects").rglob("*") if p.is_file()]
    assert objects and all(_is_read_only(p) for p in objects)  # git writes them read-only
    contents = {p: p.read_bytes() for p in objects}
    archive = tmp_path / "backup-20260101-000000.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        tf.add(str(project / "custom_sources"), arcname="backup-20260101-000000/custom_sources")
    code.write_bytes(b"VALUE = 2\n")

    result = _restore(project, archive)
    assert result.exit_code == 0 and "Restore complete" in result.output, result.output
    assert code.read_bytes() == b"VALUE = 1\n"
    assert {p: p.read_bytes() for p in objects} == contents

    (safety,) = (project / ".dango" / "backups").glob("pre-restore-*.tar.gz")
    for path in objects:
        os.chmod(path, stat.S_IREAD)  # as git left them
    result = _restore(project, safety)
    assert result.exit_code == 0 and "Restore complete" in result.output, result.output
    assert code.read_bytes() == b"VALUE = 2\n"
    _no_temporary_files(project)


def test_a_read_only_file_with_a_second_name_outside_the_project_is_not_changed_there(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    outside = _file(tmp_path / "outside.bin", b"theirs")
    dest = project / _FILE
    dest.parent.mkdir(parents=True)
    os.link(outside, dest)
    os.chmod(outside, stat.S_IREAD)
    result = _restore(project, _archive(tmp_path, {_FILE: b"archive"}))
    assert outside.read_bytes() == b"theirs" and _is_read_only(outside)
    if os.name == "nt":  # the attribute is shared by both names, so it is not cleared
        output = _words(result.output)
        assert result.exit_code == 1 and "Restore failed" in output, output
        assert "hard link" in output and dest.read_bytes() == b"theirs", output
    else:  # POSIX replaces the name; the other name keeps the old file
        assert result.exit_code == 0, result.output
        assert dest.read_bytes() == b"archive"
    _no_temporary_files(project)


def test_a_read_only_target_of_a_link_leading_outside_is_not_touched(tmp_path: Path) -> None:
    project = _project(tmp_path)
    outside = _file(tmp_path / "outside.bin", b"theirs", read_only=True)
    (project / _FILE).parent.mkdir(parents=True)
    (project / _FILE).symlink_to(outside)
    result = _restore(project, _archive(tmp_path, {_FILE: b"archive"}))
    assert result.exit_code == 1 and "Restore incomplete" in result.output, result.output
    assert outside.read_bytes() == b"theirs" and _is_read_only(outside)


@pytest.mark.parametrize("read_only", [False, True])
def test_a_file_held_open_by_a_program(tmp_path: Path, read_only: bool) -> None:
    project = _project(tmp_path)
    dest = _file(project / _FILE, b"live", read_only=read_only)
    archive = _archive(tmp_path, {_FILE: b"archive"})
    with open(dest, "rb"):
        result = _restore(project, archive)
    if os.name == "nt":  # an honest failure that leaves the file as it was
        output = _words(result.output)
        assert result.exit_code == 1 and "Restore failed: Could not replace" in output, output
        assert "Close any program that has it open" in output, output
        assert "You can recover from the safety backup" in output, output
        assert dest.read_bytes() == b"live" and _is_read_only(dest) is read_only
    else:
        assert result.exit_code == 0, result.output
        assert dest.read_bytes() == b"archive"
    _no_temporary_files(project)


# --- the same rules with Windows' refusals imitated, so every platform runs them ------------------


class _Windows:
    """``os.replace`` that refuses like Windows, plus a record of replaces and attribute changes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, windows: bool = True) -> None:
        self.replaced: list[Path] = []
        self.changed: list[tuple[Path, bool]] = []  # (path, made writable)
        self.held: set[Path] = set()
        real_replace, real_chmod = os.replace, os.chmod

        def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
            target = Path(dst)
            if os.fspath(src).endswith(".restore-tmp"):
                self.replaced.append(target)
                if target in self.held or (os.path.lexists(target) and _is_read_only(target)):
                    raise PermissionError(13, "Access is denied")
            real_replace(src, dst, *args, **kwargs)

        def chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
            self.changed.append((Path(path), bool(mode & stat.S_IWUSR)))
            real_chmod(path, mode, *args, **kwargs)

        monkeypatch.setattr(os, "replace", replace)
        monkeypatch.setattr(os, "chmod", chmod)
        monkeypatch.setattr(f"{_HELPERS}._ON_WINDOWS", windows, raising=False)


def test_a_refused_read_only_file_is_made_writable_and_replaced_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path).resolve()
    dest = _file(project / _FILE, b"live", read_only=True)
    fake = _Windows(monkeypatch)
    result = _restore(project, _archive(tmp_path, {_FILE: b"archive"}))
    assert result.exit_code == 0 and "Restore complete" in result.output, result.output
    assert dest.read_bytes() == b"archive"
    assert fake.replaced == [dest, dest]
    assert fake.changed == [(dest, True)]


def test_a_read_only_file_that_still_cannot_be_replaced_is_left_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path).resolve()
    dest = _file(project / _FILE, b"live", read_only=True)
    fake = _Windows(monkeypatch)
    fake.held.add(dest)
    result = _restore(project, _archive(tmp_path, {_FILE: b"archive"}))
    output = _words(result.output)
    assert result.exit_code == 1 and "Restore failed: Could not replace" in output, output
    assert "Close any program that has it open" in output, output
    assert "Access is denied" in output, output
    assert dest.read_bytes() == b"live" and _is_read_only(dest)
    assert fake.replaced == [dest, dest]  # one retry, no more
    assert fake.changed == [(dest, True), (dest, False)]
    _no_temporary_files(project)


def test_a_refused_writable_file_gets_no_attribute_change_and_no_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path).resolve()
    dest = _file(project / _FILE, b"live")
    fake = _Windows(monkeypatch)
    fake.held.add(dest)
    result = _restore(project, _archive(tmp_path, {_FILE: b"archive"}))
    output = _words(result.output)
    assert result.exit_code == 1 and "Close any program that has it open" in output, output
    assert fake.replaced == [dest] and fake.changed == []
    assert dest.read_bytes() == b"live"


def test_a_hard_linked_read_only_file_gets_no_attribute_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path).resolve()
    outside = _file(tmp_path / "outside.bin", b"theirs")
    dest = project / _FILE
    dest.parent.mkdir(parents=True)
    os.link(outside, dest)
    os.chmod(outside, stat.S_IREAD)
    fake = _Windows(monkeypatch)
    result = _restore(project, _archive(tmp_path, {_FILE: b"archive"}))
    output = _words(result.output)
    assert result.exit_code == 1 and "hard link" in output, output
    assert fake.replaced == [dest] and fake.changed == []
    assert outside.read_bytes() == b"theirs" and _is_read_only(outside)


@pytest.mark.parametrize("kind", ["link", "directory"])
def test_only_a_plain_file_is_ever_made_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from dango.cli.commands.local_backup_files import replace_file

    outside = _file(tmp_path / "outside.bin", b"theirs", read_only=True)
    dest = tmp_path / "dest"
    if kind == "link":
        dest.symlink_to(outside)
    else:
        dest.mkdir()
        os.chmod(dest, stat.S_IREAD | stat.S_IEXEC)
    tmp = _file(tmp_path / "dest.restore-tmp", b"archive")
    fake = _Windows(monkeypatch)
    fake.held.add(dest)
    with pytest.raises(PermissionError, match="Close any program that has it open"):
        replace_file(tmp, dest)
    assert fake.replaced == [dest] and fake.changed == []
    assert outside.read_bytes() == b"theirs" and _is_read_only(outside)


def test_posix_never_changes_attributes_or_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path).resolve()
    dest = _file(project / _FILE, b"live", read_only=True)
    fake = _Windows(monkeypatch, windows=False)
    result = _restore(project, _archive(tmp_path, {_FILE: b"archive"}))
    output = _words(result.output)
    assert result.exit_code == 1 and "Restore failed: [Errno 13] Access is denied" in output, output
    assert fake.replaced == [dest] and fake.changed == []


@pytest.mark.parametrize("after_rename", [False, True])
def test_an_interrupt_during_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_rename: bool
) -> None:
    from dango.cli.commands.local_backup_files import replace_file

    dest = _file(tmp_path / "dest", b"live", read_only=True)
    tmp = _file(tmp_path / "dest.restore-tmp", b"archive")
    _Windows(monkeypatch)
    refusing = os.replace
    calls: list[Any] = []

    def replace(src: Any, dst: Any) -> None:
        calls.append(dst)
        if len(calls) == 1:
            refusing(src, dst)  # refused: read-only
        if after_rename:
            refusing(src, dst)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(KeyboardInterrupt):
        replace_file(tmp, dest)
    if after_rename:  # the new file is in place and must not be made read-only
        assert dest.read_bytes() == b"archive" and not _is_read_only(dest)
    else:
        assert dest.read_bytes() == b"live" and _is_read_only(dest)
