"""tests/unit/test_start_busy_port_without_lsof.py

`dango start` with a busy web port where `lsof`/`ps` cannot run (Windows) must stop nothing.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.cli.commands.platform import start
from dango.cli.helpers.process_manager import get_pid_file_path, write_pid_file
from tests.factories.scaffold_project import make_scaffold

pytestmark = pytest.mark.unit

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_STARTUP = "dango.platform.common.startup"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".dango").mkdir()
    make_scaffold(root)
    return root


@pytest.fixture
def busy_port() -> Iterator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield listener.getsockname()[1]


@pytest.fixture
def server_stand_in() -> Iterator[subprocess.Popen[bytes]]:
    """A real child of this test that plays the recorded web server."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield child
    child.kill()
    child.wait(timeout=20)


@pytest.fixture
def no_tools_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither `lsof` nor `ps` (nor `docker`) can be found, as on Windows."""
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))


def _invoke(project_root: Path, port: int, extra: list[Any] | None = None) -> tuple[Any, ...]:
    """Run `start` up to the port check; return (result, flat output, stop mocks)."""
    loader = MagicMock()
    config = loader.return_value.load_config.return_value
    config.project.name = "test-project"
    config.platform.port = port
    stops = {
        "kill_server": MagicMock(return_value=True),
        "kill": MagicMock(return_value=True),
        "docker": MagicMock(),
        "watcher": MagicMock(return_value=False),
    }
    with ExitStack() as stack:
        for target, kwargs in (
            ("dango.cli.utils.check_v01x_project", {}),
            ("dango.cli.utils.require_project_context", {"return_value": project_root}),
            ("dango.config.ConfigLoader", {"new": loader}),
            (f"{_STARTUP}.check_duckdb_version_alignment", {}),
            (f"{_STARTUP}.rotate_logs", {}),
            (f"{_STARTUP}.run_pending_migrations", {"return_value": {}}),
            (f"{_STARTUP}.cleanup_stale_dbt_lock", {"return_value": False}),
            (f"{_STARTUP}.ensure_dbt_schemas", {}),
            ("dango.cli.helpers.process_manager.kill_process", {"new": stops["kill_server"]}),
            ("dango.utils.process.kill_process", {"new": stops["kill"]}),
            ("dango.platform.DockerManager", {"new": stops["docker"]}),
            ("dango.platform.watcher_lifecycle.stop_file_watcher", {"new": stops["watcher"]}),
        ):
            stack.enter_context(patch(target, **kwargs))
        for extra_patch in extra or []:
            stack.enter_context(extra_patch)
        result = CliRunner().invoke(start, ["--yes"], obj={})
    return result, " ".join(_ANSI_RE.sub("", result.output).split()), stops


def _assert_nothing_stopped(result: Any, output: str, stops: dict[str, MagicMock]) -> None:
    assert result.exit_code == 1, output
    assert "Unexpected error" not in output
    assert "Rolling back" not in output
    assert "Nothing was stopped" in output
    for name, mock in stops.items():
        assert not mock.mock_calls, name


def _assert_port_owner_unknown(output: str, port: int) -> None:
    assert f"Port {port} is in use" in output
    assert "could not identify the program" in output
    assert "platform.port" in output
    assert "already running" not in output


@pytest.mark.usefixtures("no_tools_on_path")
class TestMissingLsof:
    def test_own_running_server_is_reported_and_left_running(
        self, project: Path, busy_port: int, server_stand_in: subprocess.Popen[bytes]
    ) -> None:
        write_pid_file(project, server_stand_in.pid)

        result, output, stops = _invoke(project, busy_port)

        _assert_nothing_stopped(result, output, stops)
        assert f"already running (PID {server_stand_in.pid})" in output
        assert "dango stop" in output
        assert server_stand_in.poll() is None
        assert json.loads(get_pid_file_path(project).read_text(encoding="utf-8"))["pid"] == (
            server_stand_in.pid
        )

    def test_port_held_by_another_program(self, project: Path, busy_port: int) -> None:
        result, output, stops = _invoke(project, busy_port)

        _assert_nothing_stopped(result, output, stops)
        _assert_port_owner_unknown(output, busy_port)

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param('{"pid": %d, "start_time": 1.0}', id="pid-reused"),
            pytest.param("%d", id="identity-unknown"),
        ],
    )
    def test_unproven_pid_record_is_not_called_this_server(
        self,
        project: Path,
        busy_port: int,
        server_stand_in: subprocess.Popen[bytes],
        record: str,
    ) -> None:
        get_pid_file_path(project).write_text(record % server_stand_in.pid, encoding="utf-8")

        result, output, stops = _invoke(project, busy_port)

        _assert_nothing_stopped(result, output, stops)
        _assert_port_owner_unknown(output, busy_port)
        assert server_stand_in.poll() is None


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_ps_that_cannot_run_uses_the_same_answer(
    project: Path, busy_port: int, error: type[OSError]
) -> None:
    """`lsof` answers but `ps` cannot run: still decided from web.pid, still nothing stopped."""

    def run(argv: list[str], **_kwargs: Any) -> MagicMock:
        if argv[0] == "lsof":
            return MagicMock(returncode=0, stdout="4242\n")
        raise error(argv[0])

    result, output, stops = _invoke(project, busy_port, [patch("subprocess.run", side_effect=run)])

    _assert_nothing_stopped(result, output, stops)
    _assert_port_owner_unknown(output, busy_port)


def test_lsof_that_is_not_executable(project: Path, busy_port: int) -> None:
    result, output, stops = _invoke(
        project, busy_port, [patch("subprocess.run", side_effect=PermissionError("lsof"))]
    )

    _assert_nothing_stopped(result, output, stops)
    _assert_port_owner_unknown(output, busy_port)
