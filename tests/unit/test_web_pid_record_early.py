"""tests/unit/test_web_pid_record_early.py

`start_fastapi_server` records the server's PID as soon as it exists, so `dango stop` finds it.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from dango.cli.helpers.process_manager import (
    read_pid_record_for_project,
    start_fastapi_server,
)
from dango.utils.process import write_pid_record

pytestmark = pytest.mark.unit

_PM = "dango.cli.helpers.process_manager"
_SLEEPS = "import time; time.sleep(60)"
_EXITS = "raise SystemExit(3)"


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[Any]]]:
    started: list[subprocess.Popen[Any]] = []
    yield started
    for child in started:
        child.kill()
        child.wait(timeout=20)


def _start(
    project_root: Path,
    code: str,
    during_wait: Callable[[subprocess.Popen[Any]], None],
    children: list[subprocess.Popen[Any]],
) -> int | None:
    """Real `start_fastapi_server`; only uvicorn is swapped and the 2 s wait is scripted."""
    real_popen = subprocess.Popen

    def popen(_argv: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        child = real_popen([sys.executable, "-c", code], **kwargs)
        children.append(child)
        return child

    with (
        patch(f"{_PM}.check_port_in_use", return_value=False),
        patch(f"{_PM}.subprocess.Popen", side_effect=popen),
        patch(f"{_PM}.time") as module_time,
    ):
        # Only this module's `time`: patching `time.sleep` would also reach `Popen.wait`.
        module_time.sleep.side_effect = lambda _s: during_wait(children[-1])
        return start_fastapi_server(project_root, host="127.0.0.1", port=1)


def _recorded_pid(project_root: Path) -> int | None:
    record = read_pid_record_for_project(project_root)
    return record.pid if record else None


def test_interrupted_during_the_startup_wait(
    tmp_path: Path, children: list[subprocess.Popen[Any]]
) -> None:
    def interrupt(_child: subprocess.Popen[Any]) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _start(tmp_path, _SLEEPS, interrupt, children)

    record = read_pid_record_for_project(tmp_path)
    assert record is not None
    assert record.pid == children[-1].pid
    assert record.start_time is not None


def test_server_that_exits_at_once_leaves_no_record(
    tmp_path: Path, children: list[subprocess.Popen[Any]]
) -> None:
    with pytest.raises(RuntimeError, match="failed to start"):
        _start(tmp_path, _EXITS, lambda child: child.wait(timeout=20), children)

    assert _recorded_pid(tmp_path) is None


def test_another_starts_record_is_not_removed(
    tmp_path: Path, children: list[subprocess.Popen[Any]]
) -> None:
    """Two starts at once: the one whose server exits must not remove the other's record."""
    other = subprocess.Popen([sys.executable, "-c", _SLEEPS])
    children.append(other)

    def other_start_records(_child: subprocess.Popen[Any]) -> None:
        children[-1].wait(timeout=20)
        write_pid_record(tmp_path / ".dango" / "web.pid", other.pid)

    with pytest.raises(RuntimeError, match="failed to start"):
        _start(tmp_path, _EXITS, other_start_records, children)

    assert _recorded_pid(tmp_path) == other.pid


def test_early_record_that_cannot_be_written_does_not_fail_the_start(
    tmp_path: Path, children: list[subprocess.Popen[Any]]
) -> None:
    waited: list[bool] = []

    def fails_before_the_wait(path: Path, pid: int) -> None:
        if not waited:
            raise OSError("disk busy")
        write_pid_record(path, pid)

    with patch(f"{_PM}.write_pid_record", side_effect=fails_before_the_wait):
        pid = _start(tmp_path, _SLEEPS, lambda _child: waited.append(True), children)

    assert pid == children[-1].pid
    assert _recorded_pid(tmp_path) == pid
