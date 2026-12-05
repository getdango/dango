"""tests/unit/test_start_port_cleanup_advice.py

The port-conflict advice of `dango start` names commands that exist on this computer.
"""

from __future__ import annotations

import re
import shutil
import socket
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from dango.cli.commands.platform import _check_docker_ports, start
from tests.factories.scaffold_project import make_scaffold

pytestmark = pytest.mark.unit

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_STARTUP = "dango.platform.common.startup"


@pytest.fixture
def busy_port() -> Iterator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        yield listener.getsockname()[1]


def _flat(output: str) -> str:
    return " ".join(_ANSI_RE.sub("", output).split())


def _docker_port_conflict(port: int, platform: str, tools: set[str]) -> str:
    """The advice `_check_docker_ports` prints for a busy port on *platform*."""
    config = MagicMock(metabase_port=port, dbt_docs_port=port)

    @click.command()
    def command() -> None:
        _check_docker_ports(config)

    def which(name: str, *_args: Any, **_kwargs: Any) -> str | None:
        return f"/usr/bin/{name}" if name in tools else None

    with (
        patch.object(sys, "platform", platform),
        patch("shutil.which", side_effect=which),
        patch("subprocess.run", side_effect=FileNotFoundError("lsof")),
    ):
        result = CliRunner().invoke(command, [])
    assert result.exit_code == 1, result.output
    # from the advice on: a debug log of the failed process lookup comes before it
    return _flat(result.output).split("Other options:", 1)[1]


class TestDockerPortConflictAdvice:
    def test_windows(self, busy_port: int) -> None:
        output = _docker_port_conflict(busy_port, "win32", {"lsof"})

        assert f'netstat -ano | findstr /C:":{busy_port} "' in output
        assert 'tasklist /FI "PID eq <PID>"' in output
        assert "do not stop it" in output
        assert "taskkill /PID <PID> /F" in output
        assert "lsof" not in output
        assert "xargs" not in output

    def test_with_lsof(self, busy_port: int) -> None:
        output = _docker_port_conflict(busy_port, "linux", {"lsof", "ss"})

        assert f"lsof -ti :{busy_port} | xargs kill -9" in output
        assert "do not stop it" in output
        assert "netstat" not in output

    def test_linux_without_lsof(self, busy_port: int) -> None:
        output = _docker_port_conflict(busy_port, "linux", {"ss"})

        assert f"ss -ltnp 'sport = :{busy_port}'" in output
        assert "kill <PID>" in output
        assert "lsof" not in output

    def test_neither_tool(self, busy_port: int) -> None:
        output = _docker_port_conflict(busy_port, "linux", set())

        assert f"Close the program using port {busy_port}" in output
        assert "lsof" not in output
        assert "netstat" not in output
        assert "kill" not in output

    def test_on_this_computer_the_command_exists(self, busy_port: int) -> None:
        """No simulation: whatever runs this test (including Windows CI) can run the advice."""
        config = MagicMock(metabase_port=busy_port, dbt_docs_port=busy_port)

        @click.command()
        def command() -> None:
            _check_docker_ports(config)

        output = _flat(CliRunner().invoke(command, []).output)

        tool = "netstat" if sys.platform == "win32" else "lsof"
        assert shutil.which(tool) is not None
        assert f"{tool} -" in output


@pytest.mark.parametrize(
    ("platform", "tools", "expected", "absent"),
    [
        pytest.param(
            "win32",
            set(),
            [
                'netstat -ano | findstr /C:":41001 "',
                'netstat -ano | findstr /C:":41002 "',
                "tasklist /FI",
                "taskkill /PID",
                "do not stop it",
            ],
            ["lsof", "xargs"],
            id="windows",
        ),
        pytest.param(
            "linux",
            {"lsof"},
            ["41001 | xargs kill -9", "41002 | xargs kill -9", "lsof -ti"],
            ["netstat", "taskkill"],
            id="lsof",
        ),
    ],
)
def test_ports_still_in_use_advice(
    tmp_path: Path, platform: str, tools: set[str], expected: list[str], absent: list[str]
) -> None:
    """The same advice when the container step reports ports it could not free."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".dango").mkdir()
    make_scaffold(root)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        web_port = probe.getsockname()[1]
    loader = MagicMock()
    config = loader.return_value.load_config.return_value
    config.project.name = "test-project"
    config.platform.port = web_port
    config.platform.metabase_port = 41001
    config.platform.dbt_docs_port = 41002

    def which(name: str, *_args: Any, **_kwargs: Any) -> str | None:
        return f"/usr/bin/{name}" if name in tools else None

    def fail_on_platform(*_args: Any) -> None:
        # simulate the platform only from here on, so earlier steps run as on this computer
        stack.enter_context(patch.object(sys, "platform", platform))
        stack.enter_context(patch("shutil.which", side_effect=which))
        raise RuntimeError("Required ports are still in use after cleanup: 41001 (Metabase).")

    with ExitStack() as stack:
        for target, kwargs in (
            ("dango.cli.utils.check_v01x_project", {}),
            ("dango.cli.utils.require_project_context", {"return_value": root}),
            ("dango.config.ConfigLoader", {"new": loader}),
            (f"{_STARTUP}.check_duckdb_version_alignment", {}),
            (f"{_STARTUP}.rotate_logs", {}),
            (f"{_STARTUP}.run_pending_migrations", {"return_value": {}}),
            (f"{_STARTUP}.ensure_dbt_schemas", {}),
            ("dango.cli.commands.platform._check_duplicate_ports", {}),
            ("dango.cli.commands.platform._check_docker_ports", {}),
            ("dango.platform.compose_exec.uses_helper", {"return_value": True}),
            (f"{_STARTUP}.ensure_duckdb_driver", {}),
            (f"{_STARTUP}.start_docker_services", {"side_effect": fail_on_platform}),
        ):
            stack.enter_context(patch(target, **kwargs))
        result = CliRunner().invoke(start, ["--yes"], obj={})

    output = _flat(result.output)
    assert result.exit_code == 1, output
    assert "Required ports are still in use" in output
    for text in expected:
        assert text in output
    for text in absent:
        assert text not in output
