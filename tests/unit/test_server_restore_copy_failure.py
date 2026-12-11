"""tests/unit/test_server_restore_copy_failure.py

A server restore that fails part-way (a full disk during a copy, or a later step).

A database file is never left half-written: each is copied next to itself and renamed into place.
The error names the safety backup and the command that puts it back (plain ``remote rollback``
never picks a safety backup), and, when the archive held a warehouse, says that the next sync may
load duplicate rows (the dlt state was already moved aside).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from dango.exceptions import CloudProvisioningError
from tests.factories import backup_shell
from tests.factories.backup_shell import ShellSSH, run_spaces_restore, sqlite_values
from tests.factories.server_restore_copy import (
    _IN_PLACE_CP,
    _PARTIAL_CP,
    _SAFETY,
    _TOP,
    _archive,
    _no_tmp_left,
    _plain,
    _project,
    _rename_onto_the_warehouse_fails,
    _run,
    _server,
    _spaces_content,
    _state_in_place,
    _warehouse_value,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def disk_fills_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every ``cp`` of the file named in ``PARTIAL_CP_NAME`` keeps 4 KiB and fails (full disk)."""
    monkeypatch.setattr(backup_shell, "_CP_SHIM", _PARTIAL_CP)
    yield


# --- remote rollback / remote backup restore --from-local --------------------------------------


@pytest.mark.parametrize("name", ["warehouse.duckdb", "auth.db"])
def test_a_full_disk_never_leaves_a_half_written_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None, name: str
) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setenv("PARTIAL_CP_NAME", name)
    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    with _server(tmp_path, project) as start, pytest.raises(CloudProvisioningError) as raised:
        restore_from_archive(ssh, str(_archive(tmp_path)))

    start.assert_called_once()
    # Every database opens: the one being copied when the disk filled is the old one, whole; the
    # warehouse, restored first, is the archive's when auth.db is the one that failed.
    assert _warehouse_value(project) == (["live"] if name == "warehouse.duckdb" else ["archive"])
    assert sqlite_values(project / ".dango" / "auth.db") == ["live"]
    _no_tmp_left(project)
    message = _plain(str(raised.value))
    assert "No space left on device" in message, message
    assert f"dango remote rollback --backup {_SAFETY}" in message, message
    if name == "warehouse.duckdb":
        # The warehouse was not replaced: its dlt state stays where it was, and no warning.
        assert _state_in_place(project), list((project / ".dlt").iterdir())
        assert "(duplicates)" not in message, message
    else:
        assert not _state_in_place(project)
        assert "(duplicates)" in message, message


def test_a_warehouse_that_cannot_be_renamed_into_place_keeps_its_dlt_state(
    tmp_path: Path,
) -> None:
    """The state is moved just before the rename and put back when the rename fails."""
    from dango.platform.cloud.backup import restore_from_archive

    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    _rename_onto_the_warehouse_fails(tmp_path / "shim")
    with _server(tmp_path, project), pytest.raises(CloudProvisioningError) as raised:
        restore_from_archive(ssh, str(_archive(tmp_path)))

    message = _plain(str(raised.value))
    assert "Input/output error" in message, message
    assert _warehouse_value(project) == ["live"]
    assert _state_in_place(project), list((project / ".dlt").iterdir())
    assert "(duplicates)" not in message, message
    _no_tmp_left(project)


def test_the_data_merge_never_copies_the_warehouse_again_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staged warehouse is removed once renamed, so the data/ merge cannot half-write it."""
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _IN_PLACE_CP)
    monkeypatch.setenv("PARTIAL_CP_NAME", "warehouse.duckdb")
    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    with _server(tmp_path, project):
        restore_from_archive(ssh, str(_archive(tmp_path)))

    assert _warehouse_value(project) == ["archive"]


def test_a_failure_after_the_copy_names_the_safety_backup_and_the_duplicates(
    tmp_path: Path,
) -> None:
    """A later step (here the permission re-apply) fails: the restored files stay, and say so."""
    from dango.platform.cloud.backup import restore_from_archive

    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    calls: list[int] = []

    def reapply(_ssh: object, _warnings: list[str]) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise CloudProvisioningError("Backup step 'reapply' failed (exit 1): boom")

    with (
        _server(tmp_path, project),
        patch("dango.platform.cloud.runner_reapply.reapply", side_effect=reapply),
        pytest.raises(CloudProvisioningError) as raised,
    ):
        restore_from_archive(ssh, str(_archive(tmp_path)))

    message = _plain(str(raised.value))
    assert "boom" in message
    assert _SAFETY in message and "dango remote rollback --backup" in message, message
    assert "(duplicates)" in message, message
    assert _warehouse_value(project) == ["archive"]


def test_a_failed_restore_without_a_warehouse_does_not_warn_about_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None
) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setenv("PARTIAL_CP_NAME", "auth.db")
    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    with _server(tmp_path, project), pytest.raises(CloudProvisioningError) as raised:
        restore_from_archive(ssh, str(_archive(tmp_path, warehouse=False)))

    message = _plain(str(raised.value))
    assert f"dango remote rollback --backup {_SAFETY}" in message, message
    assert "(duplicates)" not in message, message
    assert (project / ".dlt" / "pipelines" / "mine" / "state.json").is_file()


def test_a_successful_restore_replaces_each_database_whole(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    with _server(tmp_path, project):
        result = restore_from_archive(ssh, str(_archive(tmp_path)))

    assert _warehouse_value(project) == ["archive"]
    assert sqlite_values(project / ".dango" / "auth.db") == ["archive"]
    assert (project / "dbt" / "models" / "m.sql").read_text(encoding="utf-8") == "select 1\n"
    assert any("(duplicates)" in w for w in result.warnings), result.warnings
    _no_tmp_left(project)


# --- remote backup restore (Spaces, run on the server) ------------------------------------------


@pytest.mark.parametrize("name", ["warehouse.duckdb", "auth.db"])
def test_a_spaces_restore_that_runs_out_of_disk_keeps_each_database_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None, name: str
) -> None:
    monkeypatch.setenv("PARTIAL_CP_NAME", name)
    project = _project(tmp_path)
    _spaces_content(tmp_path)
    with pytest.raises(CloudProvisioningError) as raised:
        run_spaces_restore(tmp_path, project, _TOP)

    assert sqlite_values(project / ".dango" / "auth.db") == ["live"]
    _no_tmp_left(project)
    message = _plain(str(raised.value))
    assert "No space left on device" in message, message
    if name == "warehouse.duckdb":
        assert _warehouse_value(project) == ["live"]
        assert _state_in_place(project), list((project / ".dlt").iterdir())
        assert "(duplicates)" not in message, message
    else:
        assert _warehouse_value(project) == ["archive"]
        assert not _state_in_place(project)
        assert "(duplicates)" in message, message


def test_a_spaces_restore_whose_warehouse_cannot_be_renamed_keeps_its_dlt_state(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    _spaces_content(tmp_path)
    _rename_onto_the_warehouse_fails(tmp_path / "shim")
    with pytest.raises(CloudProvisioningError) as raised:
        run_spaces_restore(tmp_path, project, _TOP)

    message = _plain(str(raised.value))
    assert _warehouse_value(project) == ["live"]
    assert _state_in_place(project), list((project / ".dlt").iterdir())
    assert "(duplicates)" not in message, message
    _no_tmp_left(project)


# --- restore_file_cmd on its own ---------------------------------------------------------------


def test_restore_file_cmd_writes_through_a_linked_file_and_keeps_the_link(tmp_path: Path) -> None:
    from dango.platform.cloud.backup_restore import restore_file_cmd

    src = tmp_path / "staged.db"
    src.write_text("new", encoding="utf-8")
    volume = tmp_path / "volume"
    volume.mkdir()
    (volume / "real.db").write_text("old", encoding="utf-8")
    link = tmp_path / "project" / "x.db"
    link.parent.mkdir()
    link.symlink_to(volume / "real.db")
    done = _run(restore_file_cmd(str(src), str(link)), tmp_path / "shim")
    assert done.returncode == 0, done.stderr
    assert link.is_symlink() and (volume / "real.db").read_text(encoding="utf-8") == "new"
    assert not list(tmp_path.rglob("*.restore-tmp"))


def test_restore_file_cmd_refuses_a_directory_in_the_way(tmp_path: Path) -> None:
    from dango.platform.cloud.backup_restore import restore_file_cmd

    src = tmp_path / "staged.db"
    src.write_text("new", encoding="utf-8")
    dest = tmp_path / "project" / "x.db"
    dest.mkdir(parents=True)
    (dest / "inside").write_text("kept", encoding="utf-8")
    done = _run(restore_file_cmd(str(src), str(dest)), tmp_path / "shim")
    assert done.returncode != 0
    assert (dest / "inside").read_text(encoding="utf-8") == "kept"
    assert sorted(p.name for p in dest.iterdir()) == ["inside"]
    assert not list(tmp_path.rglob("*.restore-tmp"))


def test_restore_file_cmd_runs_before_rename_steps_only_after_a_whole_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None
) -> None:
    from dango.platform.cloud.backup_restore import restore_file_cmd

    monkeypatch.setenv("PARTIAL_CP_NAME", "x.db")
    src = tmp_path / "staged.db"
    src.write_bytes(b"n" * 10000)
    dest = tmp_path / "project" / "x.db"
    dest.parent.mkdir()
    dest.write_bytes(b"old")
    wal = tmp_path / "project" / "x.db-wal"
    wal.write_bytes(b"live rows")
    cmd = restore_file_cmd(str(src), str(dest), before_rename=[f"rm -f {shlex.quote(str(wal))}"])
    done = _run(cmd, tmp_path / "shim")
    assert done.returncode != 0
    assert dest.read_bytes() == b"old" and wal.read_bytes() == b"live rows"
    assert not list(tmp_path.rglob("*.restore-tmp"))
    assert re.search(r"No space left", done.stderr)
