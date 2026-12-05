"""tests/unit/test_remote_reset_metabase_volume_proof.py

``dango remote reset-metabase`` deletes saved files only once the old volume is proven gone.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner, Result

from dango.cli.commands.remote_repair import remote_reset_metabase
from dango.exceptions import CloudSSHError
from dango.platform.cloud.ssh import CommandResult
from tests.factories.root_compose_fakes import is_marker_probe, split_wrapper

pytestmark = pytest.mark.unit

_ID = "ab12cd34" * 4
_PROJECT = "dango-ab12cd34"
_VOLUME = f"{_PROJECT}_metabase-data"
_DAEMON_DOWN = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock."
_BOTH_BRANCHES = pytest.mark.parametrize("helper", [False, True], ids=["legacy", "helper"])


class _Server:
    """A server with Docker volumes; each fault is one way a removal can go wrong.

    ``held``: ``down --volumes`` exits 0 but keeps the volume (what Compose does when
    another container uses it).  ``inspect_error``: the volume check cannot be answered.
    ``drop``: ``"down"`` or ``"inspect"`` raises, as a lost SSH connection does.
    """

    def __init__(
        self,
        *,
        helper: bool,
        held: bool = False,
        absent: bool = False,
        inspect_error: str | None = None,
        drop: str | None = None,
        web_starts: bool = True,
    ) -> None:
        self.helper = helper
        self.held = held
        self.inspect_error = inspect_error
        self.drop = drop
        self.web_starts = web_starts
        self.volumes = set() if absent else {_VOLUME}
        self.commands: list[str] = []
        self.inspected: list[str] = []

    def connect(self, _ip: str) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def exec_command(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        if is_marker_probe(command):
            return CommandResult("", "", 0 if self.helper else 1)
        branches = split_wrapper(command)
        run = branches[0 if self.helper else 1] if branches else command
        if "MetabaseCredentialStore" in run:
            return CommandResult(_ID + "\n", "", 0)
        if run == "systemctl start dango-web" and not self.web_starts:
            return CommandResult("", "", 1)
        if "down-volumes metabase" in run or "down metabase --volumes" in run:
            return self._down(run)
        if run.endswith("dango-compose volume-path"):
            return self._inspect(_VOLUME)  # the helper reads its own pinned name
        if match := re.search(r"docker volume inspect (\S+)", run):
            return self._inspect(match.group(1))
        return CommandResult("", "", 0)

    def _down(self, run: str) -> CommandResult:
        if self.drop == "down":
            raise CloudSSHError("SSH connection failed: timed out")
        pinned = re.search(r"COMPOSE_PROJECT_NAME=(\S+)", run)
        name = f"{pinned.group(1)}_metabase-data" if pinned else _VOLUME
        if not self.held:
            self.volumes.discard(name)
        return CommandResult("", "", 0)

    def _inspect(self, name: str) -> CommandResult:
        self.inspected.append(name)
        if self.drop == "inspect":
            raise CloudSSHError("SSH connection failed: timed out")
        if self.inspect_error is not None:
            return CommandResult("", self.inspect_error, 1)
        if name in self.volumes:
            return CommandResult(f"/var/lib/docker/volumes/{name}/_data\n", "", 0)
        return CommandResult("[]\n", f"Error response from daemon: get {name}: no such volume", 1)

    def deletions(self) -> list[str]:
        """Commands that delete a saved file."""
        return [c for c in self.commands if re.search(r"\brm -f\b", c)]


def _reset(server: _Server, compose_name: str = _PROJECT) -> Result:
    cfg = MagicMock(droplet_ip="203.0.113.1")
    with (
        patch(
            "dango.cli.commands.remote_mgmt._load_cloud_config_with_ip",
            return_value=(cfg, Path("/project")),
        ),
        patch("dango.cli.commands.remote_mgmt._make_ssh_manager", return_value=server),
        patch(
            "dango.platform.cloud.backup.get_remote_compose_project_name",
            return_value=compose_name,
        ),
        patch("time.sleep"),
    ):
        return CliRunner().invoke(remote_reset_metabase, input="reset\n")


def _assert_stopped_safely(server: _Server, result: Result) -> str:
    """Non-zero exit, nothing deleted, and the user is told what is left and how to retry."""
    assert result.exit_code != 0, result.output
    assert server.deletions() == []
    assert "reset complete" not in click.unstyle(result.output)
    flat = " ".join(click.unstyle(result.output).split())  # Rich styles wrapped words
    assert _VOLUME in flat
    assert "were not deleted" in flat
    assert "dango remote reset-metabase" in flat
    assert "docker volume rm" not in flat
    return flat


@_BOTH_BRANCHES
def test_volume_still_present_after_down_deletes_nothing(helper: bool) -> None:
    server = _Server(helper=helper, held=True)
    flat = _assert_stopped_safely(server, _reset(server))
    assert "still on the server" in flat
    assert "dango-web was started again" in flat
    assert server.commands[-1] == "systemctl start dango-web"


@_BOTH_BRANCHES
@pytest.mark.parametrize(
    "error",
    [_DAEMON_DOWN, "", "dango-compose: bad project"],
    ids=["daemon", "silent", "refused"],
)
def test_unanswerable_volume_check_deletes_nothing(helper: bool, error: str) -> None:
    server = _Server(helper=helper, inspect_error=error)
    flat = _assert_stopped_safely(server, _reset(server))
    assert "Could not verify" in flat


@_BOTH_BRANCHES
@pytest.mark.parametrize("step", ["down", "inspect"])
def test_lost_connection_deletes_nothing_and_says_how_to_retry(helper: bool, step: str) -> None:
    server = _Server(helper=helper, drop=step)
    flat = _assert_stopped_safely(server, _reset(server))
    assert "Could not verify" in flat
    assert server.commands[-1] == "systemctl start dango-web"


def test_failed_restart_after_failed_removal_is_not_claimed_as_started() -> None:
    server = _Server(helper=False, held=True, web_starts=False)
    flat = _assert_stopped_safely(server, _reset(server))
    assert "dango-web was started again" not in flat
    assert "dango remote repair" in flat


def test_wrong_compose_name_cannot_stand_in_as_proof() -> None:
    """A fallback compose name removes nothing; its absence must not count as success."""
    server = _Server(helper=False)
    result = _reset(server, compose_name="dango-00000000")
    _assert_stopped_safely(server, result)
    assert server.volumes == {_VOLUME}
    assert set(server.inspected) == {_VOLUME}


@_BOTH_BRANCHES
def test_rerun_after_a_failed_removal_completes(helper: bool) -> None:
    server = _Server(helper=helper, held=True)
    _assert_stopped_safely(server, _reset(server))
    server.held = False
    server.commands.clear()
    result = _reset(server)
    assert result.exit_code == 0, result.output
    assert server.volumes == set()
    assert len(server.deletions()) == 2


@_BOTH_BRANCHES
def test_proof_comes_after_removal_and_before_any_deletion(helper: bool) -> None:
    server = _Server(helper=helper)
    result = _reset(server)
    assert result.exit_code == 0, result.output
    assert server.inspected == [_VOLUME]
    down = next(i for i, c in enumerate(server.commands) if "down metabase --volumes" in c)
    check = next(i for i, c in enumerate(server.commands) if "docker volume inspect" in c)
    first_delete = server.commands.index(server.deletions()[0])
    assert down < check < first_delete


@_BOTH_BRANCHES
def test_volume_already_absent_completes(helper: bool) -> None:
    """The state a rerun starts from when an earlier run stopped after the removal."""
    server = _Server(helper=helper, absent=True)
    result = _reset(server)
    assert result.exit_code == 0, result.output
    assert server.inspected == [_VOLUME]
    assert len(server.deletions()) == 2
