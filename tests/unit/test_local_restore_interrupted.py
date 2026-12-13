"""tests/unit/test_local_restore_interrupted.py

A local restore that fails or is interrupted after replacing the warehouse still resets dlt state and warns.
"""

from __future__ import annotations

import io
import os
import re
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
from click.testing import CliRunner

from tests.factories.backup_shell import make_duckdb

pytestmark = pytest.mark.unit

_WAREHOUSE = "data/warehouse.duckdb"
_LATER = "notebooks/a.py"


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m", "", text))


def _project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...] = ("mine",)
) -> tuple[Path, Path]:
    """A project with a live warehouse and dlt state for *names*; returns it and the state root."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    pipelines = tmp_path / "project" / ".dlt" / "pipelines"  # the project's own (1.0.15)
    for name in names:
        (pipelines / name).mkdir(parents=True)
        (pipelines / name / "state.json").write_text(name, encoding="utf-8")
    project = tmp_path / "project"
    make_duckdb(project / _WAREHOUSE, "live")
    (project / ".dango").mkdir()
    sources = "".join(
        f"  - name: {name}\n    type: csv\n    csv:\n      directory: data/uploads\n"
        for name in names
    )
    (project / ".dango" / "sources.yml").write_text(
        f"version: '1.0'\nsources:\n{sources}", encoding="utf-8"
    )
    return project, pipelines


def _restore(tmp_path: Path, project: Path, members: list[str]) -> Any:
    """Run ``dango backup restore`` on an archive holding *members* in this order."""
    from dango.cli.commands.local_backup import backup_group

    make_duckdb(tmp_path / "archived.duckdb", "archive")
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        for rel in members:
            data = (tmp_path / "archived.duckdb").read_bytes() if rel == _WAREHOUSE else b"x"
            info = tarfile.TarInfo(f"backup-1/{rel}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    with patch("dango.cli.commands.local_backup.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


def _warehouse(project: Path) -> str:
    conn = duckdb.connect(str(project / _WAREHOUSE), read_only=True)
    try:
        return str(conn.execute("SELECT v FROM t").fetchone()[0])
    finally:
        conn.close()


def _assert_reset_and_warned(project: Path, pipelines: Path, output: str) -> None:
    assert _warehouse(project) == "archive"
    assert not (pipelines / "mine").exists(), f"newer state left in place: {output}"
    kept = list(pipelines.glob("mine.pre-restore-*"))
    assert len(kept) == 1 and (kept[0] / "state.json").read_text(encoding="utf-8") == "mine"
    assert "(duplicates)" in _plain(output), output


def _assert_untouched(project: Path, pipelines: Path, output: str) -> None:
    assert _warehouse(project) == "live"
    assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"
    assert not list(pipelines.glob("mine.pre-restore-*"))
    assert "(duplicates)" not in _plain(output), output


def _interrupt_replace(
    monkeypatch: pytest.MonkeyPatch, target: str, *, after: bool, exc: type[BaseException]
) -> None:
    """Raise *exc* when a file is renamed onto *target*, before or *after* the rename."""
    real = os.replace

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        hit = Path(dst).as_posix().endswith(target)
        if hit and not after:
            raise exc("injected")
        real(src, dst, *args, **kwargs)
        if hit:
            raise exc("injected")

    monkeypatch.setattr(os, "replace", replace)


def _fail_state_move(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    real = Path.replace

    def replace(self: Path, target: Any) -> Path:
        if self.name == name and self.parent.name == "pipelines":
            raise PermissionError("state directory is locked")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)


# --- the warehouse was replaced -----------------------------------------------------------------


def test_a_later_file_that_cannot_be_written_still_resets_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / _LATER).mkdir(parents=True)  # a directory where the archive has a file
    result = _restore(tmp_path, project, [_WAREHOUSE, _LATER])
    assert result.exit_code == 1 and "Restore failed" in result.output, result.output
    assert "a.py" in _plain(result.output)
    _assert_reset_and_warned(project, pipelines, result.output)


def test_a_failed_sidecar_step_of_a_later_database_still_resets_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / ".dango" / "auth.db-wal").mkdir()  # cannot be deleted as a file
    result = _restore(tmp_path, project, [_WAREHOUSE, ".dango/auth.db"])
    assert result.exit_code == 1 and "Restore failed" in result.output, result.output
    _assert_reset_and_warned(project, pipelines, result.output)


@pytest.mark.parametrize("target", [_LATER, _WAREHOUSE])
def test_an_interrupt_after_the_warehouse_rename_still_resets_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """The ``_WAREHOUSE`` case lands between the warehouse's rename and the next statement."""
    project, pipelines = _project(tmp_path, monkeypatch)
    _interrupt_replace(monkeypatch, target, after=True, exc=KeyboardInterrupt)
    result = _restore(tmp_path, project, [_WAREHOUSE, _LATER])
    assert result.exit_code == 1 and "Aborted!" in result.output, result.output
    _assert_reset_and_warned(project, pipelines, result.output)


def test_a_second_warehouse_member_that_fails_does_not_cancel_the_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    real = os.replace
    renames: list[Any] = []

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(dst).as_posix().endswith(_WAREHOUSE):
            renames.append(dst)
            if len(renames) == 2:
                raise OSError("second rename failed")
        real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    result = _restore(tmp_path, project, [_WAREHOUSE, _WAREHOUSE])
    assert result.exit_code == 1 and "second rename failed" in result.output, result.output
    _assert_reset_and_warned(project, pipelines, result.output)


# --- the set-aside itself fails -----------------------------------------------------------------


def test_a_failed_set_aside_does_not_hide_the_first_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    _interrupt_replace(monkeypatch, _LATER, after=False, exc=OSError)
    _fail_state_move(monkeypatch, "mine")
    result = _restore(tmp_path, project, [_WAREHOUSE, _LATER])
    output = _plain(result.output)
    assert result.exit_code == 1, output
    assert "Restore failed: injected" in output, output
    assert "Could not move the dlt state of pipeline mine" in output, output
    assert "state directory is locked" in output and "(duplicates)" in output, output
    assert (pipelines / "mine").exists()


def test_a_failed_set_aside_does_not_replace_an_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _ = _project(tmp_path, monkeypatch)
    _interrupt_replace(monkeypatch, _LATER, after=False, exc=KeyboardInterrupt)
    _fail_state_move(monkeypatch, "mine")
    result = _restore(tmp_path, project, [_WAREHOUSE, _LATER])
    output = _plain(result.output)
    assert result.exit_code == 1 and "Aborted!" in output, output
    assert "Could not move the dlt state of pipeline mine" in output, output
    assert "Restore failed" not in output, output


def test_a_failed_set_aside_fails_an_otherwise_complete_restore_and_moves_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch, ("alpha", "mine"))
    _fail_state_move(monkeypatch, "alpha")
    result = _restore(tmp_path, project, [_WAREHOUSE, _LATER])
    output = _plain(result.output)
    assert result.exit_code == 1 and "Restore complete" not in output, output
    assert "Could not move the dlt state of pipeline alpha" in output, output
    assert "Restore failed: state directory is locked" in output, output
    assert (project / _LATER).is_file() and (pipelines / "alpha").exists()
    _assert_reset_and_warned(project, pipelines, result.output)


# --- the warehouse was not replaced: live state stays -------------------------------------------


def test_a_failed_warehouse_sidecar_step_leaves_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / f"{_WAREHOUSE}.wal").mkdir()  # cannot be deleted as a file
    result = _restore(tmp_path, project, [_WAREHOUSE])
    assert result.exit_code == 1 and "Restore failed" in result.output, result.output
    (project / f"{_WAREHOUSE}.wal").rmdir()
    _assert_untouched(project, pipelines, result.output)


@pytest.mark.parametrize("exc", [OSError, KeyboardInterrupt])
def test_a_warehouse_that_was_never_renamed_leaves_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: type[BaseException]
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    _interrupt_replace(monkeypatch, _WAREHOUSE, after=False, exc=exc)
    result = _restore(tmp_path, project, [_WAREHOUSE, _LATER])
    assert result.exit_code == 1, result.output
    assert not (project / f"{_WAREHOUSE}.restore-tmp").exists()
    _assert_untouched(project, pipelines, result.output)


def test_a_failure_before_the_warehouse_leaves_state_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / _LATER).mkdir(parents=True)
    result = _restore(tmp_path, project, [_LATER, _WAREHOUSE])
    assert result.exit_code == 1 and "Restore failed" in result.output, result.output
    _assert_untouched(project, pipelines, result.output)
