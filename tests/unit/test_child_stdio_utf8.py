"""tests/unit/test_child_stdio_utf8.py

Python children Dango starts write UTF-8 to their log files and pipes whatever the locale encoding.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from tests.factories.dlt_state_projects import isolate_home, write_sources

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
EMOJI = "\U0001f361"  # printed by the runner when a source sync starts


@pytest.fixture
def cp1252_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Windows-like parent: children would write their standard streams as cp1252."""
    isolate_home(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")


def _csv_project(tmp_path: Path) -> Path:
    from dango.platform.common.startup import run_pending_migrations

    root = tmp_path / "proj"
    data = root / "data" / "orders"
    data.mkdir(parents=True)
    (data / "orders.csv").write_text("id,name\n1,a\n2,b\n", encoding="utf-8")
    write_sources(root, {"name": "orders", "type": "csv", "csv": {"directory": "data/orders"}})
    run_pending_migrations(root)  # as `dango start` does before any web or scheduled sync
    return root


def test_web_and_scheduled_sync_succeeds_on_a_cp1252_locale(
    tmp_path: Path, cp1252_parent: None
) -> None:
    from dango.platform.sync_process import launch_sync_subprocess, read_sync_status

    root = _csv_project(tmp_path)
    process, sync_id, log_path = launch_sync_subprocess(root, ["orders"], skip_dbt=True)
    try:
        process.wait(timeout=240)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)

    log = log_path.read_bytes().decode("utf-8", errors="replace")
    status = read_sync_status(root, sync_id)
    assert status is not None, log[-3000:]
    assert status["phase"] == "completed", log[-3000:]
    assert status["rows_loaded"] == 2
    assert EMOJI in log_path.read_bytes().decode("utf-8")


def test_sync_module_run_directly_succeeds_on_a_cp1252_locale(
    tmp_path: Path, cp1252_parent: None
) -> None:
    root = _csv_project(tmp_path)
    args = {"project_root": str(root), "sources": ["orders"], "skip_dbt": True}

    done = subprocess.run(
        [sys.executable, "-m", "dango.platform.scheduling.sync_trigger", json.dumps(args)],
        cwd=root,
        capture_output=True,
        timeout=240,
        check=False,
    )

    output = (done.stdout + done.stderr).decode("cp1252", errors="replace")
    assert done.returncode == 0, output[-3000:]
    result = json.loads(done.stdout.decode("cp1252", errors="replace").strip().splitlines()[-1])
    assert result["status"] == "data_loaded", output[-3000:]


def _assert_utf8_child(env: dict[str, str] | None) -> None:
    assert env is not None, "child inherits the parent's stream encoding"
    assert env.get("PYTHONIOENCODING", "").startswith("utf-8")


def _launched_env(popen: MagicMock) -> dict[str, str] | None:
    env: dict[str, str] | None = popen.call_args.kwargs.get("env")
    return env


def test_web_server_launch_writes_utf8(tmp_path: Path, cp1252_parent: None) -> None:
    from dango.cli.helpers import process_manager

    proc = MagicMock(pid=os.getpid())
    proc.poll.return_value = None
    with (
        patch.object(process_manager, "check_port_in_use", return_value=False),
        patch.object(process_manager, "write_pid_file"),
        patch.object(process_manager.time, "sleep"),
        patch.object(process_manager.subprocess, "Popen", return_value=proc) as popen,
    ):
        process_manager.start_fastapi_server(tmp_path, port=18999)

    _assert_utf8_child(_launched_env(popen))
    env = _launched_env(popen)
    assert env is not None and env["DANGO_PROJECT_ROOT"] == str(tmp_path)


def test_file_watcher_launch_writes_utf8(tmp_path: Path, cp1252_parent: None) -> None:
    from dango.platform.local import watcher_lifecycle

    proc = MagicMock(pid=os.getpid())
    proc.poll.return_value = None
    with (
        patch.object(watcher_lifecycle, "write_pid_record"),
        patch.object(watcher_lifecycle.time, "sleep"),
        patch.object(watcher_lifecycle.subprocess, "Popen", return_value=proc) as popen,
    ):
        watcher_lifecycle.start_file_watcher(tmp_path)

    _assert_utf8_child(_launched_env(popen))


@pytest.mark.parametrize("command", ["run_sync_command", "run_validate_command"])
def test_file_watcher_commands_write_utf8(
    tmp_path: Path, cp1252_parent: None, command: str
) -> None:
    from dango.platform.local import watcher_runner

    done = MagicMock(returncode=0, stdout="", stderr="")
    proc = MagicMock(returncode=0)
    proc.communicate.return_value = ("", "")
    with (
        patch.object(watcher_runner.subprocess, "run", return_value=done) as run,
        patch.object(watcher_runner.subprocess, "Popen", return_value=proc) as popen,
    ):
        getattr(watcher_runner, command)(tmp_path)

    # the sync command runs under the watcher's time limit (Popen), validate through run()
    started = popen if command == "run_sync_command" else run
    _assert_utf8_child(started.call_args.kwargs.get("env"))


def test_marimo_launch_writes_utf8(tmp_path: Path, cp1252_parent: None) -> None:
    from dango.notebooks import manager

    proc = MagicMock(pid=os.getpid())
    proc.poll.return_value = None
    with (
        patch.object(manager.subprocess, "Popen", return_value=proc) as popen,
        patch.object(manager, "_is_marimo_responding", return_value=True),
        patch.object(manager, "write_pid_record"),
        patch.object(manager.time, "sleep"),
    ):
        manager.start_marimo(tmp_path, port=18998)

    _assert_utf8_child(_launched_env(popen))


def test_dbt_launches_write_utf8(cp1252_parent: None) -> None:
    from dango.transformation import _dbt_telemetry_env

    _assert_utf8_child(_dbt_telemetry_env())


def test_a_child_given_the_launch_environment_writes_emoji_to_its_log(
    tmp_path: Path, cp1252_parent: None
) -> None:
    from dango.transformation import _dbt_telemetry_env

    log = tmp_path / "child.log"
    with log.open("w", encoding="utf-8") as handle:
        done = subprocess.run(
            [sys.executable, "-c", "print(chr(0x1F361)); print(chr(0xE9))"],
            env=_dbt_telemetry_env(),
            stdout=handle,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
        )

    assert done.returncode == 0, log.read_bytes()
    assert log.read_text(encoding="utf-8").split() == [EMOJI, "é"]


def test_validate_dbt_cli_check_writes_utf8(tmp_path: Path, cp1252_parent: None) -> None:
    from dango.cli import validate

    done: Any = MagicMock(returncode=0, stdout="", stderr="")
    with patch.object(validate.subprocess, "run", return_value=done) as run:
        validate.ProjectValidator(tmp_path)._check_dependencies()

    dbt_calls = [c for c in run.call_args_list if "--help" in c.args[0]]
    assert dbt_calls
    _assert_utf8_child(dbt_calls[0].kwargs.get("env"))
