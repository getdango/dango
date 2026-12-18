"""tests/unit/test_server_restore_interrupted.py

A server restore whose warehouse step is cut short: the shell running it is killed, or the client
stops waiting (Ctrl-C, the SSH read timeout) while the server carries on.

The dlt state is moved aside only once the warehouse's copy is complete, right before its rename,
and that move does not depend on the staging directory (a client that stopped waiting cleans up).
A client that cannot know how far the server got warns about duplicates, names the safety backup,
and does not delete staging under a copy that still holds its lock.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from dango.exceptions import CloudProvisioningError
from tests.factories import backup_shell
from tests.factories.backup_shell import ShellSSH, make_duckdb
from tests.factories.server_restore_copy import (
    _KILLING_CP,
    _PARTIAL_CP,
    _SAFETY,
    _SLOW_CP,
    _SOURCE_GONE_CP,
    _archive,
    _ClientGivesUp,
    _plain,
    _project,
    _run,
    _server,
    _state_in_place,
    _warehouse_value,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def disk_fills_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every ``cp`` of the file named in ``PARTIAL_CP_NAME`` keeps 4 KiB and fails (full disk)."""
    monkeypatch.setattr(backup_shell, "_CP_SHIM", _PARTIAL_CP)
    yield


def test_a_kill_during_the_warehouse_copy_leaves_its_dlt_state_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The state moves only after the warehouse's copy is complete (pins where the move is)."""
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _KILLING_CP)
    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    with _server(tmp_path, project), pytest.raises(CloudProvisioningError) as raised:
        restore_from_archive(ssh, str(_archive(tmp_path)))

    assert _warehouse_value(project) == ["live"]
    assert _state_in_place(project), list((project / ".dlt").iterdir())
    assert "(duplicates)" not in _plain(str(raised.value))


def test_a_client_that_gives_up_mid_copy_still_gets_the_state_moved_and_the_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl-C or a read timeout stops the client only; the server finishes the copy.

    The state is moved there whatever the client did meanwhile (its staging is not deleted under
    the running copy), and the client, which cannot know how far the server got, warns.
    """
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SLOW_CP)
    project = _project(tmp_path)
    ssh = _ClientGivesUp(tmp_path / "shim")
    with _server(tmp_path, project), pytest.raises(CloudProvisioningError) as raised:
        restore_from_archive(ssh, str(_archive(tmp_path)))
    for process in ssh.running:
        process.wait(timeout=60)

    message = _plain(str(raised.value))
    assert "timed out" in message, message
    assert "(duplicates)" in message, message
    assert f"dango remote rollback --backup {_SAFETY}" in message, message
    assert _warehouse_value(project) == ["archive"]
    assert not _state_in_place(project), "the restored warehouse sits beside the newer dlt state"


def test_the_state_move_does_not_depend_on_the_staged_warehouse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging removed while the warehouse copy ran: the copy completed, so the state moves."""
    from dango.platform.cloud.backup_restore import restore_file_cmd
    from dango.platform.cloud.restore_pipeline_state import (
        put_back_pipeline_state_cmd,
        set_aside_pipeline_state_cmd,
    )

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SOURCE_GONE_CP)
    project = _project(tmp_path)
    staged = tmp_path / "staging" / "data" / "warehouse.duckdb"
    make_duckdb(staged, "archive")
    cmd = restore_file_cmd(
        str(staged),
        str(project / "data" / "warehouse.duckdb"),
        ["k="],
        before_rename=[set_aside_pipeline_state_cmd(str(project), "STAMP")],
        undo=[put_back_pipeline_state_cmd(str(project))],
    )
    done = _run(cmd, tmp_path / "shim")
    assert done.returncode == 0, done.stderr
    assert not staged.exists()
    assert _warehouse_value(project) == ["archive"]
    assert (project / ".dlt" / "pipelines.pre-restore-STAMP" / "mine" / "state.json").is_file()


def test_put_back_ignores_a_k_the_shell_inherited(tmp_path: Path) -> None:
    """A copy that fails before the move never moves anything back, whatever ``$k`` held."""
    from dango.platform.cloud.backup_restore import restore_file_cmd
    from dango.platform.cloud.restore_pipeline_state import (
        put_back_pipeline_state_cmd,
        set_aside_pipeline_state_cmd,
    )

    project = _project(tmp_path)
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    live_state = project / ".dlt" / "pipelines"
    (tmp_path / "parked").mkdir()
    live_state.rename(tmp_path / "parked" / "pipelines")  # no state where put-back looks
    staged = tmp_path / "staging" / "warehouse.duckdb"
    make_duckdb(staged, "archive")
    cmd = restore_file_cmd(
        str(staged),
        str(project / "data" / "warehouse.duckdb"),
        ["k="],
        before_rename=["false", set_aside_pipeline_state_cmd(str(project), "STAMP")],
        undo=[put_back_pipeline_state_cmd(str(project))],
    )
    env = {**backup_shell.shim_env(tmp_path / "shim"), "k": str(decoy)}
    done = subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True)
    assert done.returncode != 0
    assert decoy.is_dir(), "an inherited $k was moved into the project"
    assert not live_state.exists()


def test_a_failed_warehouse_copy_never_moves_an_inherited_k_into_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None
) -> None:
    """The restore's shell starts the warehouse step with ``k=``: the put-back reads only its own."""
    from dango.platform.cloud.backup import restore_from_archive

    monkeypatch.setenv("PARTIAL_CP_NAME", "warehouse.duckdb")
    project = _project(tmp_path)
    (tmp_path / "parked").mkdir()
    (project / ".dlt" / "pipelines").rename(tmp_path / "parked" / "pipelines")
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    ssh = ShellSSH(tmp_path / "shim")
    ssh._env["k"] = str(decoy)
    with _server(tmp_path, project), pytest.raises(CloudProvisioningError):
        restore_from_archive(ssh, str(_archive(tmp_path)))

    assert decoy.is_dir()
    assert not (project / ".dlt" / "pipelines").exists()


def test_an_interrupted_copy_names_the_safety_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl-C after the copy began: the interruption goes on, but the way back is printed."""
    from dango.platform.cloud.backup import restore_from_archive

    project = _project(tmp_path)
    ssh = ShellSSH(tmp_path / "shim")
    calls: list[int] = []

    def reapply(_ssh: object, _warnings: list[str]) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt

    with (
        _server(tmp_path, project),
        patch("dango.platform.cloud.runner_reapply.reapply", side_effect=reapply),
        pytest.raises(KeyboardInterrupt),
    ):
        restore_from_archive(ssh, str(_archive(tmp_path)))

    err = _plain(capsys.readouterr().err)
    assert f"dango remote rollback --backup {_SAFETY}" in err, err
    assert "(duplicates)" in err, err
