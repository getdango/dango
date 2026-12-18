"""tests/unit/test_server_restore_marker.py

N5: a server restore writes the unfinished-restore marker before its first project file changes and
removes it after its last step. A client that dies part-way (the restart guard then starts the site)
or a restore that fails after it began copying leaves it, so every server sync is refused with the
way out, and `dango remote status` says so. The server's shell steps run for real in a local bash
(`tests/factories/backup_shell`).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.exceptions import CloudProvisioningError
from dango.utils.restore_marker import MARKER, unfinished_restore_refusal
from tests.factories.backup_shell import ShellSSH, make_duckdb, make_sqlite, run_spaces_restore
from tests.factories.server_restore_copy import (
    _SAFETY,
    _archive,
    _plain,
    _project,
    _server,
    _warehouse_value,
)
from tests.factories.server_sync_locks import REPO_ROOT

pytestmark = pytest.mark.unit

_KILLED_CHILD = textwrap.dedent(
    """
    import os, sys
    from tests.factories.failure_injection import hard_kill
    from pathlib import Path
    from tests.factories.backup_shell import ShellSSH
    from tests.factories.server_restore_copy import _archive, _project, _server
    from dango.platform.cloud.backup import restore_from_archive

    tmp = Path(sys.argv[1])
    project = _project(tmp)
    archive = _archive(tmp)

    def progress(step, status):
        if (step, status) == ("restore_files", "done"):
            hard_kill(137)  # the client is killed: none of its own cleanup runs

    with _server(tmp, project):
        restore_from_archive(ShellSSH(tmp / "shim"), str(archive), on_progress=progress)
    """
)


def _marker(project: Path) -> dict[str, Any] | None:
    path = project / MARKER
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def test_a_client_killed_after_the_file_copy_leaves_server_syncs_refused(tmp_path: Path) -> None:
    """WP-158 L-4's kill point: the warehouse is restored, Metabase is not, the guard restarts."""
    run = subprocess.run(
        [sys.executable, "-c", _KILLED_CHILD, str(tmp_path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert run.returncode == 137, run.stderr[-2000:]
    project = tmp_path / "project"
    assert _warehouse_value(project) == ["archive"]  # half-restored

    marker = _marker(project)
    assert marker is not None, "a half-restored site was left with syncs allowed"
    assert marker["server"] is True
    refusal = unfinished_restore_refusal(project)
    assert refusal is not None
    text = _plain(refusal)
    assert "A restore of this server" in text
    assert "Syncs on the server are refused until a restore completes" in text
    assert f"dango remote rollback --backup {_SAFETY}" in text
    assert str(project / MARKER) in text


def test_a_completed_restore_removes_its_marker(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    with _server(tmp_path, project):
        result = restore_from_archive(ssh, str(_archive(tmp_path)))
    assert _warehouse_value(project) == ["archive"]
    assert _marker(project) is None
    assert unfinished_restore_refusal(project) is None
    assert not any("marker" in w for w in result.warnings), result.warnings
    written = [c for c in ssh.commands if "restore_incomplete.json" in c]
    assert written and "runuser -u dango --" in written[0], "the marker must be written as dango"


def test_the_marker_is_written_before_the_first_project_file_changes(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import restore_from_archive

    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    with _server(tmp_path, project):
        restore_from_archive(ssh, str(_archive(tmp_path)))
    marker_at = next(i for i, c in enumerate(ssh.commands) if "mktemp" in c and MARKER in c)
    # the first step of the copy: the staged files are handed to the service user
    handed = next(i for i, c in enumerate(ssh.commands) if "-mindepth 1 -maxdepth 1" in c)
    first_copy = next(i for i, c in enumerate(ssh.commands) if ".restore-tmp" in c)
    assert marker_at < handed < first_copy


def test_a_marker_that_cannot_be_written_stops_the_restore_before_anything_changes(
    tmp_path: Path,
) -> None:
    from dango.platform.cloud.backup import RestoreFailedError, restore_from_archive

    project = _project(tmp_path)
    (project / ".dango" / "state").write_text("not a folder", encoding="utf-8")
    with _server(tmp_path, project) as start, pytest.raises(CloudProvisioningError) as raised:
        restore_from_archive(ShellSSH(tmp_path / "shim"), str(_archive(tmp_path)))
    assert not isinstance(raised.value, RestoreFailedError)
    assert _warehouse_value(project) == ["live"]
    assert (project / ".dlt" / "pipelines" / "mine" / "state.json").read_text() == "mine"
    assert start.called, "the services were left stopped"


def test_a_restore_that_fails_mid_copy_keeps_the_marker_and_says_syncs_are_refused(
    tmp_path: Path,
) -> None:
    from dango.platform.cloud.backup import RestoreFailedError, restore_from_archive

    project = _project(tmp_path)
    # the dbt/ merge fails, after the databases were restored
    ssh = ShellSSH(tmp_path / "shim", fail_cp_match="dbt/models")
    with _server(tmp_path, project), pytest.raises(RestoreFailedError) as raised:
        restore_from_archive(ssh, str(_archive(tmp_path)))
    assert _warehouse_value(project) == ["archive"]
    assert _marker(project) is not None
    assert "Syncs on the server are refused until a restore completes" in _plain(str(raised.value))


def _spaces_content(tmp_path: Path) -> str:
    content = tmp_path / "backup-20260101-000000"
    make_duckdb(content / "data" / "warehouse.duckdb", "archive")
    make_sqlite(content / ".dango" / "auth.db", "archive")
    (content / "dbt" / "models").mkdir(parents=True)
    (content / "dbt" / "models" / "m.sql").write_text("select 1\n", encoding="utf-8")
    return content.name


def test_a_completed_spaces_restore_removes_its_marker(tmp_path: Path) -> None:
    project = _project(tmp_path)
    returned: list[list[str]] = []
    _shim, events = run_spaces_restore(
        tmp_path, project, _spaces_content(tmp_path), returned=returned
    )
    assert _marker(project) is None
    assert any("restore_incomplete.json" in e and "mktemp" in e for e in events)
    assert not any("marker" in w for w in returned[0]), returned


def test_a_spaces_restore_that_fails_mid_copy_keeps_the_marker(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import RestoreFailedError

    project = _project(tmp_path)
    with pytest.raises(RestoreFailedError) as raised:
        run_spaces_restore(tmp_path, project, _spaces_content(tmp_path), fail_cp_match="dbt/models")
    marker = _marker(project)
    assert marker is not None and marker["server"] is True
    assert marker["archive"] == "backups/backup-20260101-000000.tar.gz"
    assert "Syncs on the server are refused until a restore completes" in _plain(str(raised.value))
    text = _plain(unfinished_restore_refusal(project) or "")
    assert "A restore of this server (from backups/backup-20260101-000000.tar.gz)" in text
    assert "--backup" not in text  # this path makes no safety backup


def test_the_local_restore_marker_keeps_its_own_text(tmp_path: Path) -> None:
    from dango.utils.restore_marker import write_marker

    write_marker(tmp_path, Path("/b/backup.tar.gz"), ["mine"])
    assert "A `dango backup restore` of this project" in (
        unfinished_restore_refusal(tmp_path) or ""
    )


def _status_output(tmp_path: Path, marker_answer: str | None) -> str:
    from dango.cli.commands.remote import remote
    from dango.platform.cloud.server_status import ServerStatus, ServiceInfo
    from dango.platform.cloud.ssh import CommandResult
    from tests.unit.test_remote_management_cli import _make_loader

    def answer(command: str, timeout: int | None = None) -> CommandResult:
        if "restore_incomplete.json" in command and marker_answer is not None:
            return CommandResult(stdout=marker_answer, stderr="", exit_code=0)
        return CommandResult(stdout="", stderr="", exit_code=0)

    ssh = MagicMock()
    ssh.exec_command.side_effect = answer
    services = [ServiceInfo(name="dango-web", status="active")]
    status = ServerStatus(dango_version="1.0.15", docker_access="helper", services=services)
    with (
        patch("dango.cli.utils.require_project_context", return_value=tmp_path),
        patch("dango.config.loader.ConfigLoader", return_value=_make_loader()),
        patch("dango.platform.cloud.ssh.SSHManager", return_value=ssh),
        patch("dango.platform.cloud.server_status.collect_server_status", return_value=status),
        patch("dango.platform.cloud.server_status.check_latest_pypi_version", return_value=None),
        patch("dango.platform.cloud.server_status.local_client_version", return_value="1.0.15"),
    ):
        result = CliRunner().invoke(remote, ["status"], obj={"project_root": tmp_path})
    assert result.exit_code == 0, result.output
    return _plain(re.sub(r"\x1b\[[0-9;]*m", "", result.output))


def test_remote_status_names_an_unfinished_restore(tmp_path: Path) -> None:
    content = json.dumps({"archive": "/srv/dango/backups/deploy/b.tar.gz", "server": True})
    out = _status_output(tmp_path, f"DANGO-RESTORE-UNFINISHED\n{content}")
    assert "Restore not finished" in out
    assert "A restore of this server (from /srv/dango/backups/deploy/b.tar.gz)" in out


def test_remote_status_counts_an_unreadable_marker(tmp_path: Path) -> None:
    out = _status_output(tmp_path, "DANGO-RESTORE-UNFINISHED\n")
    assert "Restore not finished" in out


@pytest.mark.parametrize("answer", [None, ""])
def test_remote_status_without_a_marker_says_nothing(tmp_path: Path, answer: str | None) -> None:
    assert "Restore not finished" not in _status_output(tmp_path, answer)
