"""tests/unit/test_start_stops_only_what_it_started.py

A `dango start` that cannot go on must only undo what that same run started.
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
_PM = "dango.cli.helpers.process_manager"
_WATCHER = "dango.platform.watcher_lifecycle"
_MIGRATION = "dango.platform.common.metabase_credential_migration"
_HOLD_WAREHOUSE = (
    "import duckdb, sys; c = duckdb.connect(sys.argv[1]); "
    "print('held', flush=True); sys.stdin.readline(); c.close()"
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".dango").mkdir()
    make_scaffold(root)
    (root / "data").mkdir(exist_ok=True)
    return root


@pytest.fixture
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def server_stand_in() -> Iterator[subprocess.Popen[bytes]]:
    """A real child of this test that plays the recorded web server."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield child
    child.kill()
    child.wait(timeout=20)


@pytest.fixture
def warehouse_holder(project: Path) -> Iterator[None]:
    """Another process that has the warehouse open for writing, as a running sync does."""
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLD_WAREHOUSE, str(project / "data" / "warehouse.duckdb")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "held"
        yield
    finally:
        child.communicate("\n", timeout=30)


class _Run:
    """One `dango start` with every service step replaced by a recorder."""

    def __init__(self, project_root: Path, port: int) -> None:
        self.project_root = project_root
        self.loader = MagicMock()
        config = self.loader.return_value.load_config.return_value
        config.project.name = "test-project"
        config.project.organization = None
        config.platform.port = port
        config.platform.auto_sync = False
        config.platform.watch_directories = ["data/uploads"]
        self.platform = config.platform
        self.docker = MagicMock()
        self.start_docker = MagicMock()
        self.setup_metabase = MagicMock(return_value={"already_configured": True})
        self.start_server: MagicMock | None = MagicMock(return_value=4242)
        self.stop_server = MagicMock(return_value=True)
        self.start_watcher = MagicMock(return_value=4343)
        self.stop_watcher = MagicMock(return_value=False)
        self.uses_helper = True
        self.extra: list[Any] = []

    def invoke(self, *, schemas: bool = False) -> tuple[Any, str]:
        """Run it; ``schemas=True`` keeps the real warehouse schema step."""
        targets: list[tuple[str, dict[str, Any]]] = [
            ("dango.cli.utils.check_v01x_project", {}),
            ("dango.cli.utils.require_project_context", {"return_value": self.project_root}),
            ("dango.config.ConfigLoader", {"new": self.loader}),
            (f"{_STARTUP}.check_duckdb_version_alignment", {}),
            (f"{_STARTUP}.rotate_logs", {}),
            (f"{_STARTUP}.run_pending_migrations", {"return_value": {}}),
            (f"{_STARTUP}.cleanup_stale_dbt_lock", {"return_value": False}),
            ("dango.cli.commands.platform._check_duplicate_ports", {}),
            ("dango.cli.commands.platform._check_docker_ports", {}),
            ("dango.platform.compose_exec.uses_helper", {"return_value": self.uses_helper}),
            ("dango.platform.DockerManager", {"new": self.docker}),
            (f"{_STARTUP}.ensure_duckdb_driver", {}),
            (f"{_STARTUP}.start_docker_services", {"new": self.start_docker}),
            ("dango.config.credentials.ensure_sensitive_artifact_gitignores", {}),
            (
                "dango.security.legacy_backup_artifacts.legacy_backup_artifact_warning",
                {"return_value": None},
            ),
            (f"{_STARTUP}.metabase_startup_work_pending", {"return_value": False}),
            (f"{_STARTUP}.wait_for_metabase_if_needed", {"return_value": True}),
            (
                f"{_MIGRATION}.complete_metabase_credential_migration",
                {"return_value": {"status": "not_required"}},
            ),
            (f"{_STARTUP}.setup_metabase_if_needed", {"new": self.setup_metabase}),
            (f"{_STARTUP}.apply_metabase_duckdb_lock_if_needed", {}),
            (f"{_STARTUP}.import_dashboards", {"return_value": None}),
            (f"{_PM}.stop_fastapi_server", {"new": self.stop_server}),
            (f"{_WATCHER}.kill_orphan_watchers", {"return_value": 0}),
            (f"{_WATCHER}.start_file_watcher", {"new": self.start_watcher}),
            (f"{_WATCHER}.stop_file_watcher", {"new": self.stop_watcher}),
            ("requests.get", {"return_value": MagicMock(status_code=200)}),
            ("webbrowser.open", {}),
        ]
        if not schemas:
            targets.append((f"{_STARTUP}.ensure_dbt_schemas", {}))
        if self.start_server is not None:
            targets.append((f"{_PM}.start_fastapi_server", {"new": self.start_server}))
        with ExitStack() as stack:
            for target, kwargs in targets:
                stack.enter_context(patch(target, **kwargs))
            for extra_patch in self.extra:
                stack.enter_context(extra_patch)
            result = CliRunner().invoke(start, ["--yes"], obj={})
        return result, " ".join(_ANSI_RE.sub("", result.output).split())

    def assert_nothing_stopped(self) -> None:
        for name in ("stop_server", "stop_watcher", "docker"):
            assert not getattr(self, name).mock_calls, name


def _recorded_pid(project_root: Path) -> int:
    return int(json.loads(get_pid_file_path(project_root).read_text(encoding="utf-8"))["pid"])


@pytest.mark.usefixtures("warehouse_holder")
class TestWarehouseLocked:
    def test_running_server_is_left_running(
        self, project: Path, free_port: int, server_stand_in: subprocess.Popen[bytes]
    ) -> None:
        write_pid_file(project, server_stand_in.pid)
        run = _Run(project, free_port)

        result, output = run.invoke(schemas=True)

        assert result.exit_code == 1, output
        run.assert_nothing_stopped()
        run.start_docker.assert_not_called()
        assert "using the warehouse" in output
        assert "Nothing was stopped" in output
        assert "Unexpected error" not in output
        assert "Rolling back" not in output
        assert "IO Error" not in output
        assert server_stand_in.poll() is None
        assert _recorded_pid(project) == server_stand_in.pid

    def test_without_a_server_nothing_is_stopped_either(
        self, project: Path, free_port: int
    ) -> None:
        run = _Run(project, free_port)

        result, output = run.invoke(schemas=True)

        assert result.exit_code == 1, output
        run.assert_nothing_stopped()
        assert "using the warehouse" in output


class TestUnexpectedErrorRollback:
    def test_project_that_cannot_be_found_stops_nothing(
        self, project: Path, free_port: int
    ) -> None:
        run = _Run(project, free_port)
        run.extra.append(
            patch("dango.cli.utils.require_project_context", side_effect=ValueError("no project"))
        )

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.assert_nothing_stopped()
        assert "Unexpected error: no project" in output
        assert "nothing to roll back" in output

    def test_before_anything_started(self, project: Path, free_port: int) -> None:
        run = _Run(project, free_port)
        run.extra.append(
            patch(f"{_STARTUP}.ensure_dbt_schemas", side_effect=ValueError("broken [warehouse]"))
        )

        result, output = run.invoke(schemas=True)

        assert result.exit_code == 1, output
        run.assert_nothing_stopped()
        assert "Unexpected error: broken [warehouse]" in output
        assert "nothing to roll back" in output
        assert "Rolling back" not in output

    def test_after_containers_only_containers_are_stopped(
        self, project: Path, free_port: int
    ) -> None:
        run = _Run(project, free_port)
        run.setup_metabase.side_effect = ValueError("boom")

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.docker.return_value.stop_services.assert_called_once_with()
        run.stop_server.assert_not_called()
        run.stop_watcher.assert_not_called()
        assert "Rolling back" in output

    def test_a_failure_inside_the_container_step_removes_partial_containers(
        self, project: Path, free_port: int
    ) -> None:
        run = _Run(project, free_port)
        run.start_docker.side_effect = OSError("compose broke")

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.docker.return_value.stop_services.assert_called_once_with()
        run.stop_server.assert_not_called()
        run.stop_watcher.assert_not_called()

    def test_after_the_web_server_started_it_is_stopped_but_no_watcher(
        self, project: Path, free_port: int
    ) -> None:
        run = _Run(project, free_port)
        run.extra.append(patch("requests.get", side_effect=OSError("not up")))
        run.extra.append(patch("dango.utils.process.is_process_running", return_value=True))
        run.extra.append(patch("time.sleep", side_effect=ValueError("boom")))

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.stop_server.assert_called_once_with(project, verbose=False)
        run.docker.return_value.stop_services.assert_called_once_with()
        run.stop_watcher.assert_not_called()

    def test_after_the_watcher_started_everything_started_is_stopped(
        self, project: Path, free_port: int
    ) -> None:
        run = _Run(project, free_port)
        run.platform.auto_sync = True
        run.platform.watch_directories = None  # fails just after the watcher has started

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.start_watcher.assert_called_once_with(project)
        run.stop_server.assert_called_once_with(project, verbose=False)
        run.docker.return_value.stop_services.assert_called_once_with()
        # once before starting the watcher (leftover cleanup), once in the rollback
        assert run.stop_watcher.call_count == 2


class TestServerAlreadyRunning:
    def test_free_port_stops_before_any_container_step(
        self, project: Path, free_port: int, server_stand_in: subprocess.Popen[bytes]
    ) -> None:
        """`platform.port` was changed while the server was running."""
        write_pid_file(project, server_stand_in.pid)
        run = _Run(project, free_port)
        run.start_server = None  # the real function, should it be reached
        run.uses_helper = False
        listing = MagicMock(return_value=MagicMock(returncode=0, stdout="abc123\n"))
        run.extra.append(patch("subprocess.run", listing))

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.assert_nothing_stopped()
        run.start_docker.assert_not_called()
        listing.assert_not_called()
        assert f"already running (PID {server_stand_in.pid})" in output
        assert "Nothing was stopped" in output
        assert "dango stop" in output
        assert server_stand_in.poll() is None
        assert _recorded_pid(project) == server_stand_in.pid

    def test_old_format_pid_file_is_not_called_this_server(
        self, project: Path, free_port: int, server_stand_in: subprocess.Popen[bytes]
    ) -> None:
        """A bare PID may have been reused: say so, and still stop nothing."""
        get_pid_file_path(project).write_text(str(server_stand_in.pid), encoding="utf-8")
        run = _Run(project, free_port)

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.assert_nothing_stopped()
        run.start_docker.assert_not_called()
        assert "cannot tell whether it is this project's web server" in output
        assert "delete .dango/web.pid" in output
        assert "already running" not in output
        assert server_stand_in.poll() is None

    def test_server_recorded_during_the_run_keeps_its_containers(
        self, project: Path, free_port: int, server_stand_in: subprocess.Popen[bytes]
    ) -> None:
        """A second `dango start` that recorded its server while this one was working."""
        run = _Run(project, free_port)
        run.start_server = None

        def record_other_server(*_args: Any) -> dict[str, bool]:
            write_pid_file(project, server_stand_in.pid)
            return {"already_configured": True}

        run.setup_metabase.side_effect = record_other_server

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.assert_nothing_stopped()
        assert f"already running (PID {server_stand_in.pid})" in output
        assert "Rolling back" not in output
        assert server_stand_in.poll() is None
        assert _recorded_pid(project) == server_stand_in.pid

    def test_other_web_start_failures_still_stop_the_containers(
        self, project: Path, free_port: int
    ) -> None:
        run = _Run(project, free_port)
        run.start_server = MagicMock(side_effect=RuntimeError("no uvicorn"))

        result, output = run.invoke()

        assert result.exit_code == 1, output
        run.docker.return_value.stop_services.assert_called_once_with()
        assert "Web UI failed to start" in output

    def test_record_of_a_reused_pid_does_not_block_the_start(
        self, project: Path, free_port: int, server_stand_in: subprocess.Popen[bytes]
    ) -> None:
        get_pid_file_path(project).write_text(
            json.dumps({"pid": server_stand_in.pid, "start_time": 1.0}), encoding="utf-8"
        )
        run = _Run(project, free_port)

        result, output = run.invoke()

        assert result.exit_code == 0, output
        assert run.start_server is not None
        run.start_server.assert_called_once()
        run.assert_nothing_stopped()
        assert server_stand_in.poll() is None
