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
import subprocess
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dango.exceptions import CloudProvisioningError
from tests.factories import backup_shell
from tests.factories.backup_shell import (
    ShellSSH,
    duckdb_state,
    make_duckdb,
    make_sqlite,
    run_spaces_restore,
    sqlite_values,
)

pytestmark = pytest.mark.unit

_B = "dango.platform.cloud.backup"
_TOP = "backup-20260101-000000"
_SAFETY = "/srv/dango/backups/deploy/pre-restore-20260101-000000.tar.gz"

#: ``cp`` that, when the file named in PARTIAL_CP_NAME is written, keeps only its first 4 KiB and
#: fails like a full disk: what an in-place copy leaves behind when the disk fills.
_PARTIAL_CP = """#!/bin/sh
for last; do :; done
if [ -n "$CP_LOG" ]; then printf '%s\\t%s\\n' "${RUNUSER_AS:-root}" "$last" >> "$CP_LOG"; fi
/bin/cp "$@" || exit $?
[ -n "$PARTIAL_CP_NAME" ] || exit 0
if [ -d "$last" ]; then t="$last/$PARTIAL_CP_NAME"; else t="$last"; fi
case "$t" in
  */"$PARTIAL_CP_NAME"|*/"$PARTIAL_CP_NAME".restore-tmp) ;;
  *) exit 0 ;;
esac
[ -f "$t" ] || exit 0
python3 -c 'import os, sys; os.truncate(sys.argv[1], 4096)' "$t"
echo "cp: $t: No space left on device" >&2
exit 1
"""


def _plain(text: str) -> str:
    return " ".join(text.split())


@pytest.fixture
def disk_fills_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(backup_shell, "_CP_SHIM", _PARTIAL_CP)
    yield


def _project(tmp_path: Path) -> Path:
    """A server project: live warehouse and auth.db, and dlt state in the project's ``.dlt``."""
    project = tmp_path / "project"
    make_duckdb(project / "data" / "warehouse.duckdb", "live")
    make_sqlite(project / ".dango" / "auth.db", "live")
    (project / ".dlt" / "pipelines" / "mine").mkdir(parents=True)
    (project / ".dlt" / "pipelines" / "mine" / "state.json").write_text("mine", encoding="utf-8")
    return project


def _archive(tmp_path: Path, *, warehouse: bool = True) -> Path:
    content = tmp_path / "content" / _TOP
    (content / "dbt" / "models").mkdir(parents=True)
    (content / "dbt" / "models" / "m.sql").write_text("select 1\n", encoding="utf-8")
    (content / "manifest.json").write_text("{}", encoding="utf-8")
    if warehouse:
        make_duckdb(content / "data" / "warehouse.duckdb", "archive")
    make_sqlite(content / ".dango" / "auth.db", "archive")
    archive = tmp_path / "backups" / f"{_TOP}.tar.gz"
    archive.parent.mkdir(parents=True)
    with tarfile.open(archive, mode="w:gz") as tf:
        tf.add(str(content), arcname=_TOP)
    return archive


@contextmanager
def _server(tmp_path: Path, project: Path) -> Iterator[MagicMock]:
    (tmp_path / "staging-root").mkdir(exist_ok=True)
    with (
        patch(f"{_B}.PROJECT_DIR", str(project)),
        patch(f"{_B}.RESTORE_STAGING_ROOT", str(tmp_path / "staging-root")),
        patch(f"{_B}.create_backup", return_value=MagicMock(archive_path=_SAFETY)),
        patch(f"{_B}.stop_services"),
        patch(f"{_B}.start_services") as start,
        patch(f"{_B}.verify_health", return_value=True),
        patch(f"{_B}._get_metabase_volume_path", return_value=None),
    ):
        yield start


def _warehouse_value(project: Path) -> list[str]:
    return duckdb_state(project / "data" / "warehouse.duckdb")[1]


def _no_tmp_left(project: Path) -> None:
    assert not list(project.rglob("*.restore-tmp")), "a partial copy was left in the project"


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
    assert "(duplicates)" in message, message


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


def test_a_spaces_restore_that_runs_out_of_disk_keeps_the_warehouse_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None
) -> None:
    monkeypatch.setenv("PARTIAL_CP_NAME", "warehouse.duckdb")
    project = _project(tmp_path)
    content = _archive(tmp_path).parent.parent / "content" / _TOP
    content.rename(tmp_path / _TOP)
    with pytest.raises(CloudProvisioningError) as raised:
        run_spaces_restore(tmp_path, project, _TOP)

    assert _warehouse_value(project) == ["live"]
    _no_tmp_left(project)
    message = _plain(str(raised.value))
    assert "No space left on device" in message, message
    assert "(duplicates)" in message, message


# --- restore_file_cmd on its own ---------------------------------------------------------------


def _run(cmd: str, shim: Path) -> subprocess.CompletedProcess[str]:
    env = backup_shell.shim_env(shim)
    return subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True)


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
