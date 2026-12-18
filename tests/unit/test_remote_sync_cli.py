"""tests/unit/test_remote_sync_cli.py

Tests for the ``dango remote sync`` CLI command (TASK-040c).
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.cli.main import cli
from dango.exceptions import CloudSSHError

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_PATCH_MGMT = "dango.cli.commands.remote_mgmt"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _make_cloud_cfg() -> MagicMock:
    cfg = MagicMock()
    cfg.droplet_id = 12345
    cfg.droplet_ip = "1.2.3.4"
    cfg.ssh_key_path = ".dango/ssh/id_ed25519"
    return cfg


def _make_ssh_mock(stdout: str = "", stderr: str = "", success: bool = True) -> MagicMock:
    ssh = MagicMock()
    result = MagicMock()
    result.stdout = stdout
    result.stderr = stderr
    result.success = success
    ssh.exec_command.return_value = result
    return ssh


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestRemoteSyncCommand:
    """Tests for dango remote sync."""

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_no_wait_triggers_background(self, mock_load, mock_ssh_maker, tmp_path):
        cloud_cfg = _make_cloud_cfg()
        mock_load.return_value = (cloud_cfg, tmp_path)
        ssh = _make_ssh_mock()
        mock_ssh_maker.return_value = ssh

        runner = CliRunner()
        result = runner.invoke(cli, ["remote", "sync", "my_source"], catch_exceptions=False)

        assert result.exit_code == 0
        assert "Sync triggered" in result.output
        ssh.connect.assert_called_once_with("1.2.3.4")
        ssh.disconnect.assert_called_once()
        # The command is `sh -c <script>`; the script guards `cd`, backgrounds only the sync
        cmd_arg = ssh.exec_command.call_args[0][0]
        assert cmd_arg.startswith("sh -c ")
        script = shlex.split(cmd_arg)[2]
        assert script.startswith("cd / || {")
        assert (
            "\nnohup runuser -u dango -- timeout --kill-after=60 3600 env DANGO_CLOUD_MODE=true"
            in script
        )
        assert "nohup cd" not in script
        assert "> /dev/null 2>&1 &\n" in script
        assert ssh.exec_command.call_args[1] == {"timeout": 30, "check": False}

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_no_wait_failed_exec_exits_nonzero(self, mock_load, mock_ssh_maker, tmp_path):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        ssh = _make_ssh_mock(stderr="boom", success=False)
        mock_ssh_maker.return_value = ssh

        runner = CliRunner()
        result = runner.invoke(cli, ["remote", "sync", "my_source"])

        assert result.exit_code == 1
        assert "Sync triggered" not in result.output
        assert "boom" in result.output
        ssh.disconnect.assert_called_once()

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_no_wait_early_exit_reports_remote_message(self, mock_load, mock_ssh_maker, tmp_path):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        ssh = _make_ssh_mock(stderr="command exited early with status 7\n", success=False)
        mock_ssh_maker.return_value = ssh

        result = CliRunner().invoke(cli, ["remote", "sync", "my_source"])

        assert result.exit_code == 1
        assert "command exited early with status 7" in _ANSI_RE.sub("", result.output)
        assert "Sync triggered" not in result.output
        ssh.disconnect.assert_called_once()

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_no_wait_started_output_is_success(self, mock_load, mock_ssh_maker, tmp_path):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        mock_ssh_maker.return_value = _make_ssh_mock(stdout="started pid=4242\n")

        result = CliRunner().invoke(cli, ["remote", "sync", "my_source"])

        assert result.exit_code == 0
        assert "Sync triggered" in result.output

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_cli_cloud_ssh_error_is_reported(self, mock_load, mock_ssh_maker, tmp_path):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        ssh = _make_ssh_mock()
        ssh.exec_command.side_effect = CloudSSHError("channel timed out")
        mock_ssh_maker.return_value = ssh

        result = CliRunner().invoke(cli, ["remote", "sync", "my_source"])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)  # not a raw CloudSSHError traceback
        assert "channel timed out" in result.output
        ssh.disconnect.assert_called_once()

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_no_wait_failed_exec_default_message(self, mock_load, mock_ssh_maker, tmp_path):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        ssh = _make_ssh_mock(stderr="", success=False)
        mock_ssh_maker.return_value = ssh

        result = CliRunner().invoke(cli, ["remote", "sync", "my_source"])

        assert result.exit_code == 1
        assert "Could not start sync" in result.output

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_wait_blocks_and_shows_result(self, mock_load, mock_ssh_maker, tmp_path):
        cloud_cfg = _make_cloud_cfg()
        mock_load.return_value = (cloud_cfg, tmp_path)

        json_result = json.dumps({"status": "success", "duration_seconds": 12.3, "record_id": 1})
        ssh = _make_ssh_mock(stdout=json_result)
        mock_ssh_maker.return_value = ssh

        runner = CliRunner()
        result = runner.invoke(
            cli, ["remote", "sync", "my_source", "--wait"], catch_exceptions=False
        )

        assert result.exit_code == 0
        plain = _ANSI_RE.sub("", result.output)
        assert "Sync completed" in plain
        assert "12.3s" in plain
        # Should not use nohup when --wait is set
        cmd_arg = ssh.exec_command.call_args[0][0]
        assert "nohup" not in cmd_arg

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_full_refresh_passed_through(self, mock_load, mock_ssh_maker, tmp_path):
        cloud_cfg = _make_cloud_cfg()
        mock_load.return_value = (cloud_cfg, tmp_path)
        ssh = _make_ssh_mock()
        mock_ssh_maker.return_value = ssh

        runner = CliRunner()
        result = runner.invoke(
            cli, ["remote", "sync", "my_source", "--full-refresh"], catch_exceptions=False
        )

        assert result.exit_code == 0
        cmd_arg = ssh.exec_command.call_args[0][0]
        # Parse the JSON payload from the command
        # The command looks like: sh -c '...nohup sudo -u dango ... '{...}' > ...
        assert '"full_refresh": true' in cmd_arg or '"full_refresh":true' in cmd_arg

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_backfill_parsed_and_sent(self, mock_load, mock_ssh_maker, tmp_path):
        cloud_cfg = _make_cloud_cfg()
        mock_load.return_value = (cloud_cfg, tmp_path)
        ssh = _make_ssh_mock()
        mock_ssh_maker.return_value = ssh

        runner = CliRunner()
        result = runner.invoke(
            cli, ["remote", "sync", "my_source", "--backfill", "7d"], catch_exceptions=False
        )

        assert result.exit_code == 0
        cmd_arg = ssh.exec_command.call_args[0][0]
        assert '"backfill_days": 7' in cmd_arg or '"backfill_days":7' in cmd_arg

    def test_invalid_backfill_errors(self):
        runner = CliRunner()
        # Even without cloud config, backfill validation should fail first
        # We need to mock cloud config loading to not fail before backfill check
        with (
            patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip") as mock_load,
            patch(f"{_PATCH_MGMT}._make_ssh_manager"),
        ):
            mock_load.return_value = (_make_cloud_cfg(), Path("/fake"))
            result = runner.invoke(cli, ["remote", "sync", "my_source", "--backfill", "abc"])

        assert result.exit_code != 0
        assert "Invalid duration" in result.output

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_wait_failed_sync_exits_nonzero(self, mock_load, mock_ssh_maker, tmp_path):
        cloud_cfg = _make_cloud_cfg()
        mock_load.return_value = (cloud_cfg, tmp_path)

        json_result = json.dumps(
            {"status": "failed", "duration_seconds": 5, "record_id": 2, "error": "DB timeout"}
        )
        ssh = _make_ssh_mock(stdout=json_result)
        mock_ssh_maker.return_value = ssh

        runner = CliRunner()
        result = runner.invoke(cli, ["remote", "sync", "my_source", "--wait"])

        assert result.exit_code != 0
        assert "Sync failed" in result.output
        assert "DB timeout" in result.output


@pytest.mark.unit
class TestRemoteSyncErrorEscaping:
    """Remote error text with markup-like content prints literally."""

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_wait_failure_with_markup_text(self, mock_load, mock_ssh_maker, tmp_path):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        payload = json.dumps({"status": "failed", "error": "boom [/x] [red]oops[/red]"})
        mock_ssh_maker.return_value = _make_ssh_mock(stdout=payload)
        result = CliRunner().invoke(cli, ["remote", "sync", "src", "--wait"])
        assert result.exit_code == 1
        assert "MarkupError" not in repr(result.exception)
        assert "boom [/x] [red]oops[/red]" in _ANSI_RE.sub("", result.output)

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_stderr_with_markup_text(self, mock_load, mock_ssh_maker, tmp_path):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        mock_ssh_maker.return_value = _make_ssh_mock(stderr="bad [/x] thing", success=False)
        for args in (["src", "--wait"], ["src"]):
            result = CliRunner().invoke(cli, ["remote", "sync", *args])
            assert result.exit_code == 1
            assert "MarkupError" not in repr(result.exception)
            assert "bad [/x] thing" in _ANSI_RE.sub("", result.output)


_LIMITED = "runuser -u dango -- timeout --kill-after=60 3600 env DANGO_CLOUD_MODE=true"


@pytest.mark.unit
class TestRemoteSyncServerLimit:
    """The server limits a remote sync (it has no other starter that could): coreutils `timeout`
    runs as the dango user, right before the sync, so its stop signal reaches the sync's group."""

    @pytest.mark.parametrize("args", [["my_source", "--wait"], ["my_source"]])
    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_the_server_command_runs_the_sync_under_the_limit(
        self, mock_load, mock_ssh_maker, tmp_path, args
    ):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        ssh = _make_ssh_mock(stdout=json.dumps({"status": "success", "duration_seconds": 1}))
        mock_ssh_maker.return_value = ssh
        CliRunner().invoke(cli, ["remote", "sync", *args], catch_exceptions=False)
        assert _LIMITED in ssh.exec_command.call_args[0][0]

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_limit_stop_prints_no_raw_result_json(self, mock_load, mock_ssh_maker, tmp_path):
        """L-5: the server's raw result line is not shown; its own progress text still is."""
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        raw = (
            "Sync interrupted. Progress saved\n"
            '{"record_id": 9, "status": "failed", "duration_seconds": 118.3, '
            '"error": "Sync stopped by a signal", "interrupted": true}'
        )
        ssh = _make_ssh_mock(stdout=raw, success=False)
        ssh.exec_command.return_value.exit_code = 124
        mock_ssh_maker.return_value = ssh
        result = CliRunner().invoke(cli, ["remote", "sync", "my_source", "--wait"])
        assert result.exit_code == 1
        assert "record_id" not in result.output
        assert "Sync interrupted. Progress saved" in result.output
        assert "stopped at the 60-minute limit" in " ".join(_ANSI_RE.sub("", result.output).split())

    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_other_failure_codes_keep_the_server_text_as_it_is(
        self, mock_load, mock_ssh_maker, tmp_path
    ):
        """Only the limit stop drops the raw result line; any other failed command shows all."""
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        raw = '{"record_id": 9, "status": "failed", "duration_seconds": 1.0}'
        ssh = _make_ssh_mock(stdout=raw, success=False)
        ssh.exec_command.return_value.exit_code = 2
        mock_ssh_maker.return_value = ssh
        result = CliRunner().invoke(cli, ["remote", "sync", "my_source", "--wait"])
        assert result.exit_code == 1
        assert "record_id" in result.output

    @pytest.mark.parametrize(("code", "outcome"), [(124, "Sync failed"), (137, "outcome unknown")])
    @patch(f"{_PATCH_MGMT}._make_ssh_manager")
    @patch(f"{_PATCH_MGMT}._load_cloud_config_with_ip")
    def test_a_sync_stopped_at_the_limit_says_so(
        self, mock_load, mock_ssh_maker, tmp_path, code, outcome
    ):
        mock_load.return_value = (_make_cloud_cfg(), tmp_path)
        ssh = _make_ssh_mock(stdout="", success=False)
        ssh.exec_command.return_value.exit_code = code
        mock_ssh_maker.return_value = ssh
        result = CliRunner().invoke(cli, ["remote", "sync", "my_source", "--wait"])
        assert result.exit_code == 1
        plain = " ".join(_ANSI_RE.sub("", result.output).split())
        assert "stopped at the 60-minute limit" in plain
        assert outcome in plain
