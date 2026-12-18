"""tests/unit/test_windows_deploy_refusal.py

``dango deploy`` and ``dango remote push`` send files with rsync, which native Windows does not
provide.  There they stop with a plain message before any key, server or connection is made;
elsewhere nothing changes.  The platform is monkeypatched, so these run everywhere.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from dango.cli.commands import mcp_remote
from dango.cli.commands.deploy import deploy
from dango.cli.commands.remote import remote
from dango.exceptions import CloudProvisioningError
from dango.platform.cloud import rsync_transport

pytestmark = pytest.mark.unit

_WINDOWS = "dango.platform.cloud.rsync_transport.native_windows"


def _assert_plain_refusal(text: str) -> None:
    assert "WSL" in text
    assert "macOS or Linux" in text
    assert "Traceback" not in text


class TestRequirePushSupported:
    def test_refuses_on_windows_and_names_wsl(self) -> None:
        with patch(_WINDOWS, return_value=True), pytest.raises(CloudProvisioningError) as caught:
            rsync_transport.require_push_supported()
        _assert_plain_refusal(str(caught.value))

    def test_allows_other_platforms(self) -> None:
        with patch(_WINDOWS, return_value=False):
            rsync_transport.require_push_supported()

    @pytest.mark.parametrize(
        ("name", "expected"), [("win32", True), ("linux", False), ("darwin", False)]
    )
    def test_only_win32_is_native_windows(
        self, monkeypatch: pytest.MonkeyPatch, name: str, expected: bool
    ) -> None:
        monkeypatch.setattr(rsync_transport.sys, "platform", name)
        assert rsync_transport.native_windows() is expected


def test_the_real_platform_decides() -> None:
    """On a Windows runner this is the proof that the unpatched check refuses."""
    expected = sys.platform == "win32"
    if expected:
        with pytest.raises(CloudProvisioningError):
            rsync_transport.require_push_supported()
    else:
        rsync_transport.require_push_supported()


class TestDeployRefusal:
    @pytest.fixture
    def project(self, tmp_path: Path) -> Path:
        (tmp_path / ".dango").mkdir()
        return tmp_path

    def _invoke(
        self, project: Path, args: list[str], *, windows: bool
    ) -> tuple[Result, dict[str, MagicMock], MagicMock, MagicMock]:
        handlers = {
            name: MagicMock() for name in ("_handle_do_deploy", "_handle_byos", "_handle_reconnect")
        }
        with (
            patch(_WINDOWS, return_value=windows),
            patch("dango.cli.utils.find_project_root", return_value=project),
            patch.multiple("dango.cli.commands.deploy", **handlers),
            patch("dango.platform.cloud.ssh.SSHManager.generate_key_pair") as make_key,
            patch("dango.platform.cloud.digitalocean.DigitalOceanClient") as do_client,
            patch("dango.cli.commands.orphan_notice.warn_untracked_droplets"),
        ):
            result = CliRunner().invoke(deploy, args, obj={"project_root": project}, input="1\n")
        return result, handlers, make_key, do_client

    @pytest.mark.parametrize(
        "args",
        [
            ["--non-interactive"],
            ["--byos", "--server-ip", "203.0.113.5"],
            [],  # the interactive wizard
        ],
    )
    def test_windows_refuses_before_anything_is_made(self, project: Path, args: list[str]) -> None:
        result, handlers, make_key, do_client = self._invoke(project, args, windows=True)

        assert result.exit_code != 0
        _assert_plain_refusal(result.output)
        assert "Select deployment provider" not in result.output  # refused before the wizard
        for handler in handlers.values():
            handler.assert_not_called()
        make_key.assert_not_called()
        do_client.assert_not_called()
        assert not (project / ".dango" / "cloud_key").exists()
        assert not (project / ".dango" / "cloud.yml").exists()

    def test_other_platforms_reach_the_handler(self, project: Path) -> None:
        result, handlers, _key, _do = self._invoke(project, ["--non-interactive"], windows=False)

        assert result.exit_code == 0, result.output
        handlers["_handle_do_deploy"].assert_called_once()

    def test_reconnect_is_not_refused(self, project: Path) -> None:
        """Reconnecting writes cloud.yml for an existing server and sends no files."""
        _r, handlers, _key, _do = self._invoke(
            project, ["--reconnect", "--ip", "203.0.113.5"], windows=True
        )

        handlers["_handle_reconnect"].assert_called_once()

    def test_destroy_is_not_refused(self, project: Path) -> None:
        with (
            patch(_WINDOWS, return_value=True),
            patch("dango.cli.utils.find_project_root", return_value=project),
            patch(
                "dango.cli.commands.deploy._load_deploy_config", side_effect=RuntimeError("reached")
            ),
        ):
            result = CliRunner().invoke(
                deploy, ["destroy", "--force"], obj={"project_root": project}
            )

        assert "WSL" not in result.output


class TestRemotePushRefusal:
    def test_windows_refuses_before_reading_the_deployment_or_connecting(
        self, tmp_path: Path
    ) -> None:
        with (
            patch(_WINDOWS, return_value=True),
            patch("dango.cli.commands.remote._require_cloud_deployment") as cloud,
            patch("dango.cli.commands.remote._connect_ssh") as connect,
            patch("dango.platform.cloud.deployer.push_deploy") as push,
        ):
            result = CliRunner().invoke(remote, ["push", "--dry-run"], obj={})

        assert result.exit_code != 0
        _assert_plain_refusal(result.output)
        cloud.assert_not_called()
        connect.assert_not_called()
        push.assert_not_called()

    def test_other_platforms_continue(self, tmp_path: Path) -> None:
        cfg = MagicMock(droplet_ip="10.0.0.1", deploy_branch=None)
        with (
            patch(_WINDOWS, return_value=False),
            patch(
                "dango.cli.commands.remote._require_cloud_deployment", return_value=(cfg, tmp_path)
            ),
            patch("dango.cli.commands.remote._connect_ssh") as connect,
            patch("dango.platform.cloud.deployer.push_deploy", side_effect=RuntimeError("reached")),
        ):
            CliRunner().invoke(remote, ["push", "--dry-run"], obj={})

        connect.assert_called_once()

    def test_mcp_push_refuses_on_windows(self) -> None:
        with (
            patch(_WINDOWS, return_value=True),
            patch.object(mcp_remote, "_get_project_root") as root,
            patch.object(mcp_remote, "_cloud") as cloud,
        ):
            out = mcp_remote.remote_push(dry_run=True)

        _assert_plain_refusal(out["error"])
        root.assert_not_called()
        cloud.assert_not_called()
