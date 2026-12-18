"""tests/unit/test_local_restore_unfinished.py

The unfinished-restore marker of a local restore: when it is written, kept and removed.
"""

from __future__ import annotations

import io
import os
import re
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from tests.factories.backup_shell import make_duckdb
from tests.factories.dlt_state_projects import isolate_home
from tests.factories.restore_stop_runs import MARKER, NAME, NEWER, prepare, rows, sync

pytestmark = pytest.mark.unit

_WAREHOUSE = "data/warehouse.duckdb"
_LATER = "notebooks/a.py"


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m", "", text))


def _project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...] = ("mine",)
) -> tuple[Path, Path]:
    home = tmp_path / "home"
    isolate_home(monkeypatch, home)
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    pipelines = tmp_path / "project" / ".dlt" / "pipelines"  # the project's own (1.0.15)
    for name in names:
        (pipelines / name).mkdir(parents=True)
        (pipelines / name / "state.json").write_text(name, encoding="utf-8")
    project = tmp_path / "project"
    make_duckdb(project / _WAREHOUSE, "live")
    _sources(project, names)
    return project, pipelines


def _sources(project: Path, names: tuple[str, ...]) -> None:
    (project / ".dango").mkdir(exist_ok=True)
    body = "".join(
        f"  - name: {name}\n    type: csv\n    csv:\n      directory: data/uploads\n"
        for name in names
    )
    (project / ".dango" / "sources.yml").write_text(
        f"version: '1.0'\nsources:\n{body}", encoding="utf-8"
    )


def _archive(tmp_path: Path, members: list[str]) -> Path:
    (tmp_path / "archived.duckdb").unlink(missing_ok=True)
    make_duckdb(tmp_path / "archived.duckdb", "archive")
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        for rel in members:
            data = (tmp_path / "archived.duckdb").read_bytes() if rel == _WAREHOUSE else b"x"
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return archive


def _restore(tmp_path: Path, project: Path, members: list[str]) -> Any:
    from dango.cli.commands.local_backup import backup_group

    archive = _archive(tmp_path, members)
    with patch("dango.cli.commands.local_backup.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


def _on_rename(
    monkeypatch: pytest.MonkeyPatch, target: str, action: Any, *, once: bool = True
) -> None:
    """Run *action* just before a file is renamed onto a path ending in *target*."""
    real = os.replace
    done: list[bool] = []

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(dst).as_posix().endswith(target) and not (once and done):
            done.append(True)
            action()
        real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace)


def _raise(exc: BaseException) -> Any:
    def action() -> None:
        raise exc

    return action


def _kept(pipelines: Path, name: str = "mine") -> list[Path]:
    return list(pipelines.glob(f"{name}.pre-restore-*"))


def test_state_is_aside_and_the_marker_written_before_the_warehouse_is_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    seen: list[tuple[bool, bool]] = []
    _on_rename(
        monkeypatch,
        _WAREHOUSE,
        lambda: seen.append(((pipelines / "mine").exists(), (project / MARKER).is_file())),
    )
    result = _restore(tmp_path, project, [_WAREHOUSE, _LATER])
    assert result.exit_code == 0, result.output
    assert seen == [(False, True)]
    assert not (project / MARKER).exists() and len(_kept(pipelines)) == 1


def test_the_marker_is_there_before_the_first_file_of_a_restore_with_a_warehouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    seen: list[tuple[bool, bool]] = []
    _on_rename(
        monkeypatch,
        _LATER,
        lambda: seen.append(((pipelines / "mine").exists(), (project / MARKER).is_file())),
    )
    assert _restore(tmp_path, project, [_LATER, _WAREHOUSE]).exit_code == 0
    assert seen == [(True, True)]


@pytest.mark.parametrize("target", [_LATER, _WAREHOUSE])
@pytest.mark.parametrize("exc", [OSError("injected"), KeyboardInterrupt()])
def test_a_failure_that_leaves_the_warehouse_unchanged_leaves_no_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, exc: BaseException
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    _on_rename(monkeypatch, target, _raise(exc))
    result = _restore(tmp_path, project, [_LATER, _WAREHOUSE])
    assert result.exit_code == 1, result.output
    assert (pipelines / "mine" / "state.json").read_text(encoding="utf-8") == "mine"
    assert not _kept(pipelines) and not (project / MARKER).exists()


def test_state_that_cannot_be_put_back_keeps_syncs_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    real = Path.replace

    def replace(self: Path, target: Any) -> Path:
        if ".pre-restore-" in self.name:
            raise PermissionError("state directory is locked")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    _on_rename(monkeypatch, _WAREHOUSE, _raise(OSError("injected")))
    result = _restore(tmp_path, project, [_WAREHOUSE])
    output = _plain(result.output)
    assert result.exit_code == 1 and "Restore failed: injected" in output, output
    assert "state directory is locked" in output, output
    assert "Syncs are refused" in output, output
    assert (project / MARKER).is_file() and len(_kept(pipelines)) == 1


def test_state_that_cannot_be_moved_keeps_syncs_refused_until_a_restore_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    real = Path.replace

    def replace(self: Path, target: Any) -> Path:
        if self.name == "mine":
            raise PermissionError("state directory is locked")
        return real(self, target)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "replace", replace)
        result = _restore(tmp_path, project, [_WAREHOUSE])
    output = _plain(result.output)
    assert result.exit_code == 1 and "Syncs are refused" in output, output
    assert (project / MARKER).is_file() and (pipelines / "mine").exists()

    assert _restore(tmp_path, project, [_WAREHOUSE]).exit_code == 0
    assert not (project / MARKER).exists() and not (pipelines / "mine").exists()


@pytest.mark.parametrize("members", [[_LATER], [_LATER, _WAREHOUSE]])
def test_an_earlier_unfinished_restore_is_not_cleared_without_a_replaced_warehouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, members: list[str]
) -> None:
    project, _ = _project(tmp_path, monkeypatch)
    (project / MARKER).parent.mkdir(parents=True, exist_ok=True)
    (project / MARKER).write_text("{}", encoding="utf-8")
    if _WAREHOUSE in members:
        _on_rename(monkeypatch, _WAREHOUSE, _raise(OSError("injected")))
    result = _restore(tmp_path, project, members)
    assert "Syncs are refused" in _plain(result.output), result.output
    assert (project / MARKER).is_file()


def test_restoring_again_resets_the_pipelines_the_unfinished_restore_knew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore killed after sources.yml was replaced: the old source's state is still handled."""
    project, pipelines = _project(tmp_path, monkeypatch, ("mine",))
    (project / MARKER).parent.mkdir(parents=True, exist_ok=True)
    (project / MARKER).write_text('{"pipelines": ["mine", "../x", 3]}', encoding="utf-8")
    _sources(project, ("other",))
    result = _restore(tmp_path, project, [_WAREHOUSE])
    assert result.exit_code == 0, result.output
    assert not (pipelines / "mine").exists() and len(_kept(pipelines)) == 1
    assert not (project / MARKER).exists()


def test_a_cleared_warehouse_wal_without_a_new_warehouse_keeps_syncs_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    (project / f"{_WAREHOUSE}.wal").write_bytes(b"committed rows not yet in the main file")
    monkeypatch.setattr("dango.cli.commands.local_backup._create_safety_backup", lambda root: None)
    _on_rename(monkeypatch, _WAREHOUSE, _raise(OSError("injected")))
    result = _restore(tmp_path, project, [_WAREHOUSE])
    assert result.exit_code == 1, result.output
    assert "Syncs are refused" in _plain(result.output), result.output
    assert (project / MARKER).is_file() and (pipelines / "mine").exists()


def test_a_restore_without_a_warehouse_writes_no_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    seen: list[bool] = []
    _on_rename(monkeypatch, _LATER, lambda: seen.append((project / MARKER).exists()))
    assert _restore(tmp_path, project, [_LATER]).exit_code == 0
    assert seen == [False] and (pipelines / "mine").exists()


@pytest.mark.parametrize("content", [None, "not json"])
def test_a_marked_project_is_not_synced_and_the_message_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    from dango.utils.sync_history import load_sync_history

    isolate_home(monkeypatch, tmp_path / "home")
    project = tmp_path / "project"
    archive = prepare(project)
    (project / MARKER).parent.mkdir(parents=True, exist_ok=True)
    (project / MARKER).write_text(
        content or f'{{"archive": "{archive.as_posix()}"}}', encoding="utf-8"
    )
    result = sync(project, NEWER + 2)
    assert result["status"] == "failed", result
    assert "did not finish" in result["error"] and "dango backup restore" in result["error"]
    if content is None:
        assert "older.tar.gz" in result["error"]
    assert "`dango backup` lists the backups in .dango/backups" in result["error"]
    assert f"delete {MARKER} to sync anyway" in result["error"]
    assert rows(project) == list(range(1, NEWER + 1))
    assert "did not finish" in load_sync_history(project, NAME)[0]["error_message"]


def test_an_interrupt_right_after_the_early_state_rename_puts_the_state_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, pipelines = _project(tmp_path, monkeypatch)
    real = os.replace

    def replace(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        real(src, dst, *args, **kwargs)
        if ".pre-restore-" in Path(dst).name:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", replace)
    result = _restore(tmp_path, project, [_WAREHOUSE])
    assert result.exit_code == 1 and "Aborted!" in result.output, result.output
    assert (pipelines / "mine" / "state.json").is_file() and not _kept(pipelines)
    assert not (project / MARKER).exists()


def test_a_warehouse_that_will_not_be_written_writes_no_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warehouse linked to outside the project is skipped, so a killed restore must not mark it."""
    project, pipelines = _project(tmp_path, monkeypatch)
    outside = tmp_path / "external" / "warehouse.duckdb"
    outside.parent.mkdir()
    os.replace(project / _WAREHOUSE, outside)
    os.symlink(outside, project / _WAREHOUSE)
    seen: list[bool] = []
    _on_rename(monkeypatch, _LATER, lambda: seen.append((project / MARKER).exists()))
    result = _restore(tmp_path, project, [_LATER, _WAREHOUSE])
    assert "Restore incomplete" in _plain(result.output), result.output
    assert seen == [False] and (pipelines / "mine").exists()
