"""tests/unit/test_server_restore_marker_review.py

N5, the server unfinished-restore marker: the cases the #933 reviews added. A repeated failed
restore keeps naming the backup from before the first; marker values are data, never commands;
the atomic write; the texts of a marker write that fails, a guard stop, an unreadable marker.
The server's shell steps run for real in a local bash (`tests/factories/backup_shell`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dango.exceptions import CloudProvisioningError
from dango.utils.restore_marker import MARKER, unfinished_restore_refusal
from tests.factories.backup_shell import ShellSSH, run_spaces_restore
from tests.factories.server_restore_copy import (
    _SAFETY,
    _archive,
    _plain,
    _project,
    _server,
    _warehouse_value,
)
from tests.unit.test_server_restore_marker import _marker, _spaces_content

pytestmark = pytest.mark.unit


_RUN1 = "/srv/dango/backups/deploy/pre-restore-RUN1.tar.gz"
_RUN2 = "/srv/dango/backups/deploy/pre-restore-RUN2.tar.gz"


def test_a_second_failed_restore_keeps_naming_the_backup_from_before_the_first(
    tmp_path: Path,
) -> None:
    """#933 r1 M1: run 2's safety backup holds run 1's half-restored state, so the way out
    (marker, refusal, error) keeps naming run 1's."""
    from dango.platform.cloud.backup import RestoreFailedError, restore_from_archive

    project = _project(tmp_path)
    archive = str(_archive(tmp_path))
    errors: list[str] = []
    for safety in (_RUN1, _RUN2):
        ssh = ShellSSH(tmp_path / "shim", fail_cp_match="dbt/models")
        with (
            _server(tmp_path, project),
            patch(
                "dango.platform.cloud.backup.create_backup",
                return_value=MagicMock(archive_path=safety),
            ),
            pytest.raises(RestoreFailedError) as raised,
        ):
            restore_from_archive(ssh, archive)
        errors.append(_plain(str(raised.value)))

    marker = _marker(project)
    assert marker is not None
    assert marker["safety"] == _RUN1
    assert marker["safety_latest"] == _RUN2
    assert f"dango remote rollback --backup {_RUN1}" in errors[0]
    assert f"dango remote rollback --backup {_RUN1}" in errors[1]
    assert f"rollback --backup {_RUN2}" not in errors[1]
    # #933 r2 N3: run 2's own backup is offered only for an earlier restore that did complete
    assert (
        f"If that restore did complete (only its marker was left), use {_RUN2} instead"
        in (errors[1])
    )
    refusal = _plain(unfinished_restore_refusal(project) or "")
    assert f"dango remote rollback --backup {_RUN1}" in refusal
    assert _RUN2 not in refusal


def test_a_first_restore_names_its_own_safety_backup(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import RestoreFailedError, restore_from_archive

    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim", fail_cp_match="dbt/models")
    with _server(tmp_path, project), pytest.raises(RestoreFailedError):
        restore_from_archive(ssh, str(_archive(tmp_path)))
    marker = _marker(project)
    assert marker is not None and marker["safety"] == _SAFETY
    assert "safety_latest" not in marker


def test_a_spaces_restore_after_an_unfinished_one_keeps_its_safety_backup(
    tmp_path: Path,
) -> None:
    from dango.platform.cloud.backup import RestoreFailedError

    project = _project(tmp_path)
    marker_file = project / MARKER
    marker_file.parent.mkdir(parents=True, exist_ok=True)
    marker_file.write_text(json.dumps({"archive": "a", "safety": _RUN1, "server": True}))
    with pytest.raises(RestoreFailedError):
        run_spaces_restore(tmp_path, project, _spaces_content(tmp_path), fail_cp_match="dbt/models")
    marker = _marker(project)
    assert marker is not None and marker["safety"] == _RUN1
    assert f"rollback --backup {_RUN1}" in _plain(unfinished_restore_refusal(project) or "")


@pytest.mark.parametrize("failing", ["printf", "mv"])
def test_a_marker_write_that_fails_leaves_no_marker_and_no_temporary_file(
    tmp_path: Path, failing: str
) -> None:
    """#933 r1 L1: the write is atomic (a temporary file renamed into place)."""
    from dango.platform.cloud.restore_pipeline_state import restore_marker_cmd

    project = tmp_path / "project"
    shim = tmp_path / "bin"
    shim.mkdir()
    if failing == "mv":
        (shim / "mv").write_text("#!/bin/sh\necho 'mv: No space left on device' >&2\nexit 1\n")
        (shim / "mv").chmod(0o755)
        cmd = restore_marker_cmd(str(project), "/b/a.tar.gz", _SAFETY)
    else:  # a full disk part-way through the write: printf fails after writing some of it
        cmd = restore_marker_cmd(str(project), "/b/a.tar.gz", _SAFETY).replace(
            'printf "%s" "$3" > "$t"', 'printf "%.5s" "$3" > "$t" && false'
        )
        assert "&& false" in cmd
    ssh = ShellSSH(tmp_path / "shim")
    ssh._env["PATH"] = f"{shim}:{ssh._env['PATH']}"
    result = ssh.exec_command(cmd)
    assert not result.success
    state = project / ".dango" / "state"
    assert sorted(p.name for p in state.iterdir()) == []


def test_a_marker_that_cannot_be_written_says_so_and_that_nothing_changed(
    tmp_path: Path,
) -> None:
    """#933 r1 L2."""
    from dango.platform.cloud.backup import restore_from_archive

    project = _project(tmp_path)
    (project / ".dango" / "state").write_text("not a folder", encoding="utf-8")
    with _server(tmp_path, project), pytest.raises(CloudProvisioningError) as raised:
        restore_from_archive(ShellSSH(tmp_path / "shim"), str(_archive(tmp_path)))
    text = _plain(str(raised.value))
    assert "Could not write the unfinished-restore marker" in text
    assert "nothing was changed" in text


def test_a_restore_stopped_by_the_guard_after_its_copy_says_syncs_are_refused(
    tmp_path: Path,
) -> None:
    """#933 r1 L3: the restart guard fired after the first copy; the marker stays."""
    from dango.platform.cloud.backup import restore_from_archive
    from dango.platform.cloud.service_guard import ServiceGuardFiredError

    project = _project(tmp_path)

    def progress(step: str, status: str) -> None:
        if (step, status) == ("restore_metabase", "running"):
            raise ServiceGuardFiredError("The restart guard started the site.")

    with _server(tmp_path, project), pytest.raises(ServiceGuardFiredError) as raised:
        restore_from_archive(
            ShellSSH(tmp_path / "shim"), str(_archive(tmp_path)), on_progress=progress
        )
    assert _marker(project) is not None
    assert "Syncs on the server are refused until a restore completes" in _plain(str(raised.value))


def test_a_restore_stopped_by_the_guard_before_its_copy_does_not(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import restore_from_archive
    from dango.platform.cloud.service_guard import ServiceGuardFiredError

    project = _project(tmp_path)

    def progress(step: str, status: str) -> None:
        if (step, status) == ("stop_services", "done"):
            raise ServiceGuardFiredError("The restart guard started the site.")

    with _server(tmp_path, project), pytest.raises(ServiceGuardFiredError) as raised:
        restore_from_archive(
            ShellSSH(tmp_path / "shim"), str(_archive(tmp_path)), on_progress=progress
        )
    assert _marker(project) is None
    assert "Syncs on the server are refused" not in _plain(str(raised.value))


def test_an_unreadable_marker_on_a_server_gets_the_server_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#933 r1 L4."""
    marker_file = tmp_path / MARKER
    marker_file.parent.mkdir(parents=True)
    marker_file.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("DANGO_CLOUD_MODE", "true")
    assert "A restore of this server did not finish" in (unfinished_restore_refusal(tmp_path) or "")
    monkeypatch.delenv("DANGO_CLOUD_MODE")
    assert "A `dango backup restore` of this project" in (
        unfinished_restore_refusal(tmp_path) or ""
    )


_HOSTILE = "x; touch /tmp/pwned-by-marker #"


def _write_marker(project: Path, **content: object) -> None:
    path = project / MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"server": True, **content}), encoding="utf-8")


def test_a_hostile_backup_path_in_the_marker_is_never_printed_as_a_command(
    tmp_path: Path,
) -> None:
    """#933 r2 N1: the marker is written on the server; its values are data."""
    _write_marker(tmp_path, archive="a.tar.gz", safety=_HOSTILE)
    text = unfinished_restore_refusal(tmp_path) or ""
    assert "rollback --backup" not in text
    assert "unexpected backup path, shown here only as data: 'x; touch /tmp/pwned-by-marker #'" in (
        text
    )


def test_a_hostile_earlier_backup_path_is_not_carried_into_the_next_restore(
    tmp_path: Path,
) -> None:
    from dango.platform.cloud.backup import RestoreFailedError, restore_from_archive

    project = _project(tmp_path)
    _write_marker(project, archive="a.tar.gz", safety=_HOSTILE)
    ssh = ShellSSH(tmp_path / "shim", fail_cp_match="dbt/models")
    with _server(tmp_path, project), pytest.raises(RestoreFailedError) as raised:
        restore_from_archive(ssh, str(_archive(tmp_path)))
    assert "touch /tmp/pwned" not in str(raised.value)
    assert f"dango remote rollback --backup {_SAFETY}" in _plain(str(raised.value))
    marker = _marker(project)
    assert marker is not None and marker["safety"] == _SAFETY


@pytest.mark.parametrize(
    "path",
    [
        _HOSTILE,
        "/srv/dango/backups/deploy/a b.tar.gz",
        "/srv/dango/backups/../../etc/x.tar.gz",
        "relative/backups/a.tar.gz",
        "/srv/dango/backups/a.tar.gz\n; id",
        "/srv/dango/other/a.tar.gz",
    ],
)
def test_only_plain_backup_paths_become_commands(path: str) -> None:
    from dango.utils.restore_marker import backup_path_ok, rollback_advice

    assert not backup_path_ok(path)
    assert "rollback --backup" not in rollback_advice(path)


@pytest.mark.parametrize("safety", [None, "", 123, ["/srv/dango/backups/a.tar.gz"], _HOSTILE])
def test_an_earlier_marker_without_a_usable_backup_names_this_runs(safety: object) -> None:
    """#933 r2 N4 (its N2 mutant): only a plain backup path from the marker is kept."""
    from dango.platform.cloud.restore_pipeline_state import rollback_target

    assert rollback_target({"safety": safety}, _SAFETY) == _SAFETY
    assert rollback_target({"safety": _RUN1}, _SAFETY) == _RUN1


def test_a_spaces_restore_after_an_unfinished_one_names_its_backup_in_the_error(
    tmp_path: Path,
) -> None:
    """#933 r2 N2: the error no longer says no backup was made while the marker names one."""
    from dango.platform.cloud.backup import RestoreFailedError

    project = _project(tmp_path)
    _write_marker(project, archive="a", safety=_RUN1)
    with pytest.raises(RestoreFailedError) as raised:
        run_spaces_restore(tmp_path, project, _spaces_content(tmp_path), fail_cp_match="dbt/models")
    text = _plain(str(raised.value))
    assert f"dango remote rollback --backup {_RUN1}" in text
    assert "No safety backup was made" not in text


def test_a_marker_read_that_raises_does_not_stop_the_restore(tmp_path: Path) -> None:
    """#933 r2 N4 (its N4 mutant): the earlier-marker read is best effort."""
    from dango.platform.cloud.backup import restore_from_archive

    class ReadFails(ShellSSH):
        def exec_command(self, command: str, *args: Any, **kwargs: Any) -> Any:
            if "DANGO-RESTORE-UNFINISHED" in command:
                raise OSError("connection reset while reading the marker")
            return super().exec_command(command, *args, **kwargs)

    project = _project(tmp_path)
    with _server(tmp_path, project):
        restore_from_archive(ReadFails(tmp_path / "shim"), str(_archive(tmp_path)))
    assert _warehouse_value(project) == ["archive"]
    assert _marker(project) is None


def test_a_guard_stop_before_the_safety_backup_names_the_earlier_one(tmp_path: Path) -> None:
    """#933 r2 N4 (its N11 mutant)."""
    from dango.platform.cloud.backup import restore_from_archive
    from dango.platform.cloud.service_guard import ServiceGuardFiredError

    project = _project(tmp_path)
    _write_marker(project, archive="a", safety=_RUN1)

    def progress(step: str, status: str) -> None:
        if (step, status) == ("pre_restore_backup", "running"):
            raise ServiceGuardFiredError("The restart guard started the site.")

    with _server(tmp_path, project), pytest.raises(ServiceGuardFiredError) as raised:
        restore_from_archive(
            ShellSSH(tmp_path / "shim"), str(_archive(tmp_path)), on_progress=progress
        )
    assert f"dango remote rollback --backup {_RUN1}" in _plain(str(raised.value))
