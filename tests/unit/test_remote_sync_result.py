"""tests/unit/test_remote_sync_result.py

How ``remote sync --wait`` and MCP ``remote_sync`` read the server's result from its output.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner, Result

from dango.cli.commands import mcp_remote
from dango.cli.main import cli
from dango.exceptions import CloudSSHError

_MGMT = "dango.cli.commands.remote_mgmt"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CFG = SimpleNamespace(droplet_ip="192.0.2.1")
_NOISE = "\n====\nSyncing: src [/x] [red]literal[/red]\n  Found 1 file(s)\n\n"


def _line(status: str, **extra: Any) -> str:
    """The result line as the server prints it (``print(json.dumps(result))``)."""
    return json.dumps({"record_id": 1, "status": status, "duration_seconds": 12.3, **extra}) + "\n"


def _res(stdout: str = "", stderr: str = "", code: int = 0) -> SimpleNamespace:
    return SimpleNamespace(stdout=stdout, stderr=stderr, exit_code=code, success=code == 0)


def _ssh(res: SimpleNamespace | Exception) -> MagicMock:
    ssh = MagicMock()
    if isinstance(res, Exception):
        ssh.exec_command.side_effect = res
    else:
        ssh.exec_command.return_value = res
    return ssh


def _cli(tmp_path: Path, res: SimpleNamespace | Exception) -> tuple[Result, str]:
    """Run ``remote sync src --wait``; return the result and its output as one line."""
    with (
        patch(f"{_MGMT}._load_cloud_config_with_ip", return_value=(_CFG, tmp_path)),
        patch(f"{_MGMT}._make_ssh_manager", return_value=_ssh(res)),
    ):
        result = CliRunner().invoke(cli, ["remote", "sync", "src", "--wait"])
    return result, " ".join(_ANSI_RE.sub("", result.output).split())


def _mcp(tmp_path: Path, res: SimpleNamespace | Exception) -> dict[str, Any]:
    with (
        patch.object(mcp_remote, "_get_project_root", lambda: tmp_path),
        patch.object(mcp_remote, "_cloud", lambda _root: _CFG),
        patch.object(mcp_remote, "_ssh", lambda *_a: _ssh(res)),
        patch("dango.cli.commands.mcp_governance._check_source", return_value=None),
    ):
        return mcp_remote.remote_sync("src")


def _assert_unknown(result: Result, plain: str) -> None:
    assert result.exit_code == 1, plain
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert "outcome unknown" in plain
    assert "Sync failed" not in plain
    assert "Sync completed" not in plain


@pytest.mark.unit
class TestCliReadsResultAmongOtherOutput:
    def test_failed_sync_exits_nonzero(self, tmp_path: Path) -> None:
        result, plain = _cli(tmp_path, _res(_NOISE + _line("failed", error="bad file")))
        assert result.exit_code == 1, plain
        assert "Sync failed for src: bad file" in plain
        # The rest of the server's output is still shown, literally, and not the raw JSON
        assert "Syncing: src [/x] [red]literal[/red]" in plain
        assert "record_id" not in plain

    def test_successful_sync(self, tmp_path: Path) -> None:
        result, plain = _cli(tmp_path, _res(_NOISE + _line("success", rows_loaded=3)))
        assert result.exit_code == 0, plain
        assert "Sync completed for src in 12.3s." in plain
        assert "Found 1 file(s)" in plain
        assert "record_id" not in plain

    @pytest.mark.parametrize(
        "stdout",
        [
            # an unfinished line (no newline) in front of the result
            "Loading... " + _line("failed", error="bad file"),
            "step 1\rstep 2\r" + _line("failed", error="bad file").replace("\n", "\r\n"),
            _line("failed", error="bad file") + "a late message\n",
            # an earlier line that looks like a result does not win over the real one
            _line("success") + "text\n" + _line("failed", error="bad file"),
        ],
    )
    def test_result_found(self, tmp_path: Path, stdout: str) -> None:
        result, plain = _cli(tmp_path, _res(stdout))
        assert result.exit_code == 1, plain
        assert "Sync failed for src: bad file" in plain


@pytest.mark.unit
class TestCliOutcomeUnknown:
    @pytest.mark.parametrize(
        "stdout",
        [
            _NOISE,
            "",
            _NOISE + _line("success")[:40],  # cut off
            _NOISE + '{"status": "success"}\n',  # not the result line
            _NOISE + '{"record_id": 7, "name": "a row"}\n',
            _NOISE + '{"record_id": 7, "status": "success"}\n',
            _NOISE + _line("paused"),
            "[1, 2]\n",
        ],
    )
    def test_no_readable_result(self, tmp_path: Path, stdout: str) -> None:
        result, plain = _cli(tmp_path, _res(stdout))
        _assert_unknown(result, plain)
        if "Syncing" in stdout:
            assert "Syncing: src [/x] [red]literal[/red]" in plain

    @pytest.mark.parametrize("code", [-1, 1, 137])
    def test_command_ended_with_an_error_status(self, tmp_path: Path, code: int) -> None:
        result, plain = _cli(tmp_path, _res(_NOISE, stderr="Killed [/x]", code=code))
        _assert_unknown(result, plain)
        assert "Killed [/x]" in plain
        assert "Found 1 file(s)" in plain

    def test_success_line_with_an_error_status_is_not_trusted(self, tmp_path: Path) -> None:
        res = _res(_NOISE + _line("success"), code=139)
        _assert_unknown(*_cli(tmp_path, res))
        assert _mcp(tmp_path, res)["status"] == "unknown"

    def test_connection_lost_while_waiting(self, tmp_path: Path) -> None:
        result, plain = _cli(tmp_path, CloudSSHError("channel timed out"))
        _assert_unknown(result, plain)
        assert "channel timed out" in plain


@pytest.mark.unit
class TestMcpRemoteSync:
    @pytest.mark.parametrize("status", ["success", "failed"])
    def test_result_read_among_other_output(self, tmp_path: Path, status: str) -> None:
        out = _mcp(tmp_path, _res(_NOISE + _line(status, rows_loaded=0)))
        assert out == {
            "record_id": 1,
            "status": status,
            "duration_seconds": 12.3,
            "rows_loaded": 0,
        }

    def test_error_text_is_masked(self, tmp_path: Path) -> None:
        out = _mcp(tmp_path, _res(_NOISE + _line("failed", error="password=Zq9-synthetic-pw")))
        assert out["status"] == "failed"
        assert "Zq9-synthetic-pw" not in json.dumps(out)

    @pytest.mark.parametrize(
        "res",
        [
            _res(_NOISE),
            _res(""),
            _res(_NOISE, code=1),
            _res("", code=-1),
            _res("", stderr="Killed", code=137),
        ],
    )
    def test_no_result_is_unknown(self, tmp_path: Path, res: SimpleNamespace) -> None:
        out = _mcp(tmp_path, res)
        assert out["status"] == "unknown", out
        assert "outcome unknown" in out["message"]
        if res.stdout:
            assert "Found 1 file(s)" in out["output"]
        if res.stderr:
            assert out["error"] == "Killed"

    def test_connection_lost_while_waiting(self, tmp_path: Path) -> None:
        out = _mcp(tmp_path, CloudSSHError("channel timed out"))
        assert out["status"] == "unknown", out
        assert "channel timed out" in out["error"]


# The real server entry point in its own process, with only the load itself replaced.
_SERVER = """
import runpy, sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import dango.config.helpers, dango.ingestion, dango.platform.scheduling.history as history

history.record_start = lambda *a, **k: 1
history.record_failure = lambda *a, **k: None
source = SimpleNamespace(name="src", type=SimpleNamespace(value="local_files"))
config = MagicMock()
config.sources.get_source.return_value = source
dango.config.helpers.load_config = lambda *a, **k: config

def run_sync(**kwargs):
    print("Syncing: src")
    print("  Failed to load")
    sys.stdout.write("unfinished line")
    return {"failed_sources": [{"error": "bad file"}], "results": []}

dango.ingestion.run_sync = run_sync
runpy.run_module("dango.platform.scheduling.sync_trigger", run_name="__main__")
"""


@pytest.mark.unit
def test_client_reads_what_the_server_entry_point_prints(tmp_path: Path) -> None:
    import dango

    env = {
        **os.environ,
        "PYTHONPATH": str(Path(dango.__file__).parents[1]),
        "PYTHONIOENCODING": "utf-8",
        "DANGO_PROJECT_ROOT": str(tmp_path),
    }
    env.pop("DANGO_CLOUD_MODE", None)
    payload = json.dumps({"sources": ["src"], "project_root": str(tmp_path)})
    proc = subprocess.run(
        [sys.executable, "-c", _SERVER, payload],
        capture_output=True,
        encoding="utf-8",
        env=env,
        cwd=tmp_path,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Syncing: src" in proc.stdout

    result, plain = _cli(tmp_path, _res(proc.stdout, proc.stderr))
    assert result.exit_code == 1, plain
    assert "Sync failed for src: bad file" in plain
    assert _mcp(tmp_path, _res(proc.stdout, proc.stderr))["status"] == "failed"
