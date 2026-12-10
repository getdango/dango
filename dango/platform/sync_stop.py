"""dango/platform/sync_stop.py

Stop a sync subprocess its caller has given up on, together with the processes it started.

Level 2 module. Local code: runs on Windows, macOS and Linux. Only the process held by the
``Popen`` passed in, and descendants found while that process is alive, are ever signalled
(``psutil`` refuses a PID the system has reused).

POSIX: SIGTERM first. The sync subprocess turns it into an interrupt (and dlt finishes the load
jobs that are running), so locks are released and Metabase is started again by the sync itself.
SIGKILL follows after ``STOP_GRACE_SECONDS``. Windows has no catchable SIGTERM:
``terminate()`` ends the process at once.

``run_with_limit`` runs a command (the watcher's ``dango sync``) under a time limit, with this stop
at the limit and no unbounded read of its output.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
import time
import weakref
from pathlib import Path
from typing import Any

import psutil

from dango.exceptions import JobCancelledError, JobTimeoutError
from dango.logging import get_logger

logger = get_logger(__name__)

#: Seconds a signalled sync has to finish its running load jobs and clean up before it is killed.
STOP_GRACE_SECONDS = 60.0
#: Seconds a sync that already reported failure has to exit by itself before it is signalled.
SELF_EXIT_SECONDS = 30.0
_KILL_WAIT_SECONDS = 10.0
_DESCENDANT_WAIT_SECONDS = 5.0
_POLL_SECONDS = 0.2

# Processes already sent their stop signal, with the descendants seen for each
_signalled: weakref.WeakKeyDictionary[subprocess.Popen[Any], set[psutil.Process]] = (
    weakref.WeakKeyDictionary()
)


def request_stop(process: subprocess.Popen[Any]) -> None:
    """Send *process* its stop signal, once.

    A second signal would interrupt a dlt load that is still finishing its running jobs, so
    every later call for the same process does nothing.
    """
    if process in _signalled:
        return
    descendants: set[psutil.Process] = set()
    _collect(process, descendants)
    process.terminate()
    _signalled[process] = descendants


def stop_sync_process(
    project_root: Path,
    process: subprocess.Popen[Any],
    sync_id: str | None,
    *,
    reported: bool = False,
) -> None:
    """Make sure *process* and its descendants have ended; return only after that.

    *sync_id* names the sync's status file; None for a sync that writes none (``dango sync``
    started by the file watcher). *reported* is True when the sync already told the poller how it ended: it then gets
    ``SELF_EXIT_SECONDS`` to exit by itself and is left alone if it does. A scheduler timeout or
    cancellation delivered while this runs is raised again after the process has ended. A sync
    that had to be stopped gets Metabase started again if it had stopped it.
    """
    interrupted: BaseException | None = None
    wait_first = SELF_EXIT_SECONDS if reported else 0.0
    # the scheduler injects its exception once; one extra pass finishes the stop
    for _attempt in range(3):
        try:
            _stop(project_root, process, sync_id, wait_first)
            break
        except (JobTimeoutError, JobCancelledError) as exc:
            interrupted, wait_first = exc, 0.0
        except Exception:
            logger.warning("sync_process_stop_failed", pid=process.pid, exc_info=True)
            break
    if interrupted is not None:
        raise interrupted


def _stop(
    project_root: Path, process: subprocess.Popen[Any], sync_id: str | None, wait_first: float
) -> None:
    if process not in _signalled:
        if process.poll() is not None:
            return
        descendants: set[psutil.Process] = set()
        if _wait(process, wait_first, descendants):
            return
        logger.warning("sync_process_stopping", pid=process.pid, sync_id=sync_id)
        request_stop(process)
        _signalled[process] |= descendants
    descendants = _signalled[process]

    if not _wait(process, STOP_GRACE_SECONDS, descendants):
        logger.warning("sync_process_killed", pid=process.pid, sync_id=sync_id)
        process.kill()
        if not _wait(process, _KILL_WAIT_SECONDS, descendants):
            logger.error("sync_process_still_running", pid=process.pid, sync_id=sync_id)
    _end_descendants(descendants)
    _release(project_root, process, sync_id, descendants)


def _collect(process: subprocess.Popen[Any], found: set[psutil.Process]) -> None:
    """Add the current descendants of *process* to *found* (only while it is still running).

    Best effort: it must never keep the stop signal from being sent. The listed errors only, so
    an exception the scheduler injects is not swallowed here.
    """
    if process.poll() is None:
        with contextlib.suppress(psutil.Error, OSError, TypeError, ValueError):
            found.update(psutil.Process(process.pid).children(recursive=True))


def _wait(process: subprocess.Popen[Any], seconds: float, found: set[psutil.Process]) -> bool:
    """True once *process* has ended, waiting up to *seconds* and noting its descendants."""
    deadline = time.monotonic() + seconds
    while True:
        _collect(process, found)
        if process.poll() is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_SECONDS)


def _end_descendants(found: set[psutil.Process]) -> None:
    """Terminate, then kill, the descendants that outlived the sync process."""
    alive = [child for child in found if child.is_running()]
    for child in alive:
        with contextlib.suppress(psutil.Error):
            child.terminate()
    _gone, alive = psutil.wait_procs(alive, timeout=_DESCENDANT_WAIT_SECONDS)
    for child in alive:
        with contextlib.suppress(psutil.Error):
            child.kill()
    _gone, alive = psutil.wait_procs(alive, timeout=_DESCENDANT_WAIT_SECONDS)
    if alive:
        # e.g. a root-owned compose helper, which this user may not signal
        logger.warning("sync_descendants_still_running", pids=[child.pid for child in alive])


def _release(
    project_root: Path,
    process: subprocess.Popen[Any],
    sync_id: str | None,
    descendants: set[psutil.Process],
) -> None:
    """Restore what a stopped sync may have left behind (the warehouse lock ends with it)."""
    from dango.platform.common.metabase_lifecycle import restore_metabase_stopped_by
    from dango.platform.sync_process import cleanup_sync_status, read_sync_status

    pids = {process.pid} | {child.pid for child in descendants}
    status = read_sync_status(project_root, sync_id) if sync_id else None
    if status is not None and isinstance(status.get("pid"), int):
        pids.add(status["pid"])  # on Windows the venv launcher's child is the real interpreter
    restore_metabase_stopped_by(project_root, pids)
    if sync_id:
        cleanup_sync_status(project_root, sync_id=sync_id)


#: How long the output of a command that has ended is still read before it is given up.
LIMITED_DRAIN_SECONDS = 10.0
#: Beyond the stop grace: the kill, and the wait for the command's children.
_LIMITED_STOP_SLACK_SECONDS = 30.0


def run_with_limit(
    project_root: Path, argv: list[str], env: dict[str, str], limit_seconds: float
) -> subprocess.CompletedProcess[str] | None:
    """Run *argv*; past *limit_seconds* end it and its children and return None.

    For the watcher's ``dango sync``. The stop (``stop_sync_process``: stop signal, then a kill
    after the grace period, then every child it started) runs beside the read of its output, so
    a command that keeps writing while it unwinds is not blocked on a full pipe. A command that has exited is judged
    by its exit status, even when a process it left behind still holds its output open.
    """
    from dango.utils.stdio import utf8_stdio_env

    process = subprocess.Popen(
        argv,
        cwd=project_root,
        env=utf8_stdio_env(env),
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
        stdout, stderr = _drain(process, LIMITED_DRAIN_SECONDS)
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def _stop_and_drain(project_root: Path, process: subprocess.Popen[str]) -> None:
    stopper = threading.Thread(
        target=stop_sync_process, args=(project_root, process, None), daemon=True
    )
    stopper.start()
    _drain(process, STOP_GRACE_SECONDS + _LIMITED_STOP_SLACK_SECONDS + LIMITED_DRAIN_SECONDS)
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
