"""dango/platform/local/limited_run.py

Runs a command the watcher starts (``dango sync``) with a time limit: past it the command and every
process it started are stopped (``sync_stop``), and no read of its output waits without a bound.

Level 2 module. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

#: How long the output of a command that has ended is still read before it is given up.
DRAIN_SECONDS = 10.0
#: Beyond the stop grace: the kill, and the wait for the command's children.
_STOP_SLACK_SECONDS = 30.0


def run_with_limit(
    project_root: Path, argv: list[str], env: dict[str, str], limit_seconds: float
) -> subprocess.CompletedProcess[str] | None:
    """Run *argv*; past *limit_seconds* end it and its children and return None.

    The stop (``sync_stop.stop_sync_process``: stop signal, then a kill after the grace period,
    then every child it started) runs beside the read of its output, so a command that keeps
    writing while it unwinds is not blocked on a full pipe. A command that has exited is judged
    by its exit status, even when a process it left behind still holds its output open.
    """
    process = subprocess.Popen(
        argv,
        cwd=project_root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, stderr = process.communicate(timeout=limit_seconds)
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            _stop_and_drain(project_root, process)
            return None
        # it exited; only something it left behind keeps its output open
        stdout, stderr = _drain(process, DRAIN_SECONDS)
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _stop_and_drain(project_root: Path, process: subprocess.Popen[str]) -> None:
    from dango.platform.sync_stop import STOP_GRACE_SECONDS, stop_sync_process

    stopper = threading.Thread(
        target=stop_sync_process, args=(project_root, process, None), daemon=True
    )
    stopper.start()
    _drain(process, STOP_GRACE_SECONDS + _STOP_SLACK_SECONDS + DRAIN_SECONDS)
    stopper.join()


def _drain(process: subprocess.Popen[str], seconds: float) -> tuple[str, str]:
    """Read what is left of the command's output for at most *seconds*; then stop reading."""
    try:
        stdout, stderr = process.communicate(timeout=seconds)
        return stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        for pipe in (process.stdout, process.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass
        process.wait()
        return "", ""
