"""tests/unit/test_startup_busy_port_advice.py

``start_docker_services``'s "ports are still in use" error gives the commands this computer has,
and the warning not to stop Docker, instead of always ``kill -9``.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dango.platform.common.startup import start_docker_services

pytestmark = pytest.mark.unit


@pytest.fixture
def busy_port() -> Iterator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        yield server.getsockname()[1]


def _error(tmp_path: Path, port: int, platform: str, tools: set[str]) -> str:
    config = MagicMock()
    config.platform.metabase_port = port
    config.platform.dbt_docs_port = port
    with (
        patch("dango.platform.DockerManager", return_value=MagicMock()),
        patch("dango.platform.compose_exec.uses_helper", return_value=True),
        patch("dango.config.helpers.load_config", return_value=config),
        patch("sys.platform", platform),
        patch("shutil.which", lambda name: f"/bin/{name}" if name in tools else None),
        pytest.raises(RuntimeError) as raised,
    ):
        start_docker_services(tmp_path)
    return str(raised.value)


def test_platform_does_not_import_the_cli() -> None:
    """``platform/`` is a level below ``cli/`` (ARCHITECTURE.md section 3)."""
    import dango

    root = Path(dango.__file__).parent / "platform"
    offenders = [
        path.name
        for path in root.rglob("startup.py")
        if "dango.cli.helpers.start_guard" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_windows_is_not_told_to_kill_9(tmp_path: Path, busy_port: int) -> None:
    message = _error(tmp_path, busy_port, "win32", {"lsof"})

    assert f"Required ports are still in use after cleanup: {busy_port} (dbt-docs)" in message
    assert f'netstat -ano | findstr /C:":{busy_port} "' in message
    assert "taskkill /PID <PID> /F" in message
    assert "do not stop it" in message
    assert "kill -9" not in message and "lsof" not in message


def test_with_lsof_the_docker_warning_comes_with_the_command(
    tmp_path: Path, busy_port: int
) -> None:
    message = _error(tmp_path, busy_port, "linux", {"lsof"})

    assert f"lsof -ti :{busy_port} | xargs kill -9" in message
    assert "do not stop it" in message
