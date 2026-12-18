"""dango/platform/sync_deadline.py

The time limit of a sync subprocess. Only the process that started a sync enforces one: the
scheduler (the schedule's ``timeout_minutes``), the web server (``WEB_SYNC_LIMIT_MINUTES``) and the
file watcher (``WATCHER_SYNC_LIMIT_MINUTES``). A sync never limits itself, so ``dango sync`` run in
a terminal has no time limit (Ctrl+C stops it), and nothing is ever raised inside a running sync.

At the limit the starter's poller sends the stop signal once (``sync_stop.request_stop``); the
starter then calls ``finish_timed_out()``, which waits until the sync and every process it started
have ended (``sync_stop.stop_sync_process``: SIGTERM, which the sync turns into an interrupt, then
SIGKILL after the grace period; Windows ends it at once) and records what a stopped sync could not
record itself.

Level 2 module. Local code: runs on Windows, macOS and Linux, and on cloud servers.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

#: The limit of a sync started from the web UI (Sources page, ``/api/sync/trigger``).
WEB_SYNC_LIMIT_MINUTES = 60
#: The limit of a sync started by the file watcher (``dango sync`` in a subprocess).
WATCHER_SYNC_LIMIT_MINUTES = 60
#: A schedule without ``timeout_minutes``.
DEFAULT_SCHEDULE_LIMIT_MINUTES = 60


#: The limit of a sync started over SSH on a server (`dango remote sync`, MCP ``remote_sync``):
#: the server enforces it, since the client cannot stop the sync (closing the connection does not).
SERVER_SYNC_LIMIT_MINUTES = WEB_SYNC_LIMIT_MINUTES


def server_limit_prefix(
    limit_seconds: int = SERVER_SYNC_LIMIT_MINUTES * 60, kill_after: int | None = None
) -> str:
    """The coreutils ``timeout`` words that put a server-side sync command under its limit.

    Placed right before the sync command (after ``runuser``, so ``timeout`` and the sync run as
    the same user): at the limit ``timeout`` sends SIGTERM to its whole process group, the sync
    and every process it started (the sync turns it into an orderly interrupt), then SIGKILL
    after the same grace a local stop gives (``sync_stop.STOP_GRACE_SECONDS``). Its exit status
    is then 124 (stopped) or 137 (killed).
    """
    if kill_after is None:
        from dango.platform.sync_stop import STOP_GRACE_SECONDS

        kill_after = int(STOP_GRACE_SECONDS)
    return f"timeout --kill-after={int(kill_after)} {int(limit_seconds)}"


def client_wait_seconds() -> int:
    """How long an SSH client waiting for a server-limited sync tolerates silence.

    Longer than the limit plus the kill grace: the server's clock starts after the
    client's, so an equal wait gives up first and reports an unknown outcome.
    """
    from dango.platform.sync_stop import STOP_GRACE_SECONDS

    return SERVER_SYNC_LIMIT_MINUTES * 60 + int(STOP_GRACE_SECONDS) + 120


#: Exit status of ``timeout`` when the limit passed and the command ended on the stop signal.
SERVER_LIMIT_EXIT_CODE = 124
#: Exit status (128 + 9) of a command killed: by ``timeout`` after the grace, or by anything else
#: on the server (out of memory). A killed sync's outcome is unknown, so this is only a hint.
SERVER_KILLED_EXIT_CODE = 137


def server_limit_message() -> str:
    """Why a sync started over SSH ended with exit status ``SERVER_LIMIT_EXIT_CODE``."""
    return (
        f"Sync stopped: the sync was stopped at the {SERVER_SYNC_LIMIT_MINUTES}-minute limit for "
        "remote syncs. For a longer sync, use a schedule with a larger timeout_minutes"
    )


def server_killed_hint() -> str:
    """What exit status ``SERVER_KILLED_EXIT_CODE`` can mean, beside an unknown outcome."""
    return (
        "The sync was killed on the server: it may have been stopped at the "
        f"{SERVER_SYNC_LIMIT_MINUTES}-minute limit for remote syncs (and killed after the stop "
        "grace), or killed for another reason (for example when the server ran out of memory)."
    )


def schedule_limit_message(minutes: int) -> str:
    """Why a scheduled sync was stopped."""
    return (
        f"Sync stopped: it ran past the schedule's {minutes}-minute limit "
        "(timeout_minutes in schedules.yml)"
    )


def web_limit_message() -> str:
    """Why a sync started from the web UI was stopped, and how to run a longer one."""
    return (
        f"Sync stopped: it ran past the {WEB_SYNC_LIMIT_MINUTES}-minute limit for syncs "
        "started from the web UI. For a longer sync run `dango sync` in a terminal (no limit) "
        "or use a schedule with a larger timeout_minutes"
    )


def watcher_limit_message() -> str:
    """Why a sync started by the file watcher was stopped."""
    return (
        f"Sync stopped: it ran past the {WATCHER_SYNC_LIMIT_MINUTES}-minute limit for syncs "
        "started by the file watcher"
    )


def finish_timed_out(
    project_root: Path,
    process: Any,  # the sync's subprocess.Popen
    sync_id: str | None,
    sources: list[str],
    message: str,
    started_at: datetime,
    record_id: int | None = None,
) -> None:
    """End a sync that ran past its limit, then record it. Returns once nothing of it runs.

    *started_at* is a time taken before the sync was launched: a history entry at or after it was
    written by this sync. *record_id* is the starter's own execution row (None when the caller
    records its outcome itself); it is closed with *message*, which says why the sync stopped.
    """
    from dango.platform.sync_stop import stop_sync_process

    stop_sync_process(project_root, process, sync_id)
    record_stopped_sync(project_root, sources, message, started_at, record_id)


async def finish_if_timed_out(
    project_root: Path,
    process: Any,  # the sync's subprocess.Popen
    sync_id: str | None,
    sources: list[str],
    result: dict[str, Any] | None,
    started_at: datetime,
    record_id: int | None = None,
) -> None:
    """``finish_timed_out()`` for an async starter (the web server), when *result* timed out.

    The stop waits up to the grace period for the sync to unwind, so it runs in a worker thread
    and the event loop stays free.
    """
    if not (result or {}).get("timed_out"):
        return
    message = str((result or {}).get("error") or web_limit_message())
    await asyncio.to_thread(
        finish_timed_out, project_root, process, sync_id, sources, message, started_at, record_id
    )


async def run_web_sync(project_root: Path, source_name: str, label: str) -> str | None:
    """Sync *source_name* in a sync subprocess the web server starts, under the web limit.

    Opens an execution row labelled *label* and polls the sync; past the limit it is stopped with
    everything it started and recorded (``finish_if_timed_out``). Returns None when the sync
    succeeded, else why it did not: for a failed dbt transform, the reason the sync stored in the
    source's history (``transform_error``), not only "dbt models failed".
    """
    from dango.platform.scheduling.history import (
        get_scheduler_db_path,
        record_failure,
        record_start,
    )
    from dango.platform.scheduling.history_close import record_failure_if_running
    from dango.platform.sync_process import (
        cleanup_sync_status,
        launch_sync_subprocess,
        poll_sync_status,
    )

    db_path = get_scheduler_db_path(project_root)
    record_id = record_start(db_path, label, sources=[source_name])
    launched_at = datetime.now(tz=timezone.utc)
    try:
        process, sync_id, log_path = launch_sync_subprocess(
            project_root=project_root,
            sources=[source_name],
            source_label=label,
            record_id=record_id,
            max_lock_wait=300,
        )
    except Exception as exc:
        # nothing started: the row would otherwise stay "running" until the stale-row cleanup
        try:
            from dango.utils.redact import redact_project_text

            record_failure(db_path, record_id, redact_project_text(project_root, str(exc)))
        except Exception:
            logger.warning("web_sync_row_not_closed", source=source_name, exc_info=True)
        raise
    try:
        success, result = await poll_sync_status(
            project_root,
            process,
            source_name,
            sync_id=sync_id,
            log_path=log_path,
            sources=[source_name],
            max_poll_time=WEB_SYNC_LIMIT_MINUTES * 60,
            timeout_message=web_limit_message(),
        )
        await finish_if_timed_out(
            project_root, process, sync_id, [source_name], result, launched_at, record_id
        )
    finally:
        cleanup_sync_status(project_root, sync_id=sync_id)
    if success:
        return None
    error = str((result or {}).get("error") or "Sync failed")
    if (result or {}).get("dbt_error"):
        error = _stored_transform_error(project_root, source_name) or error
    try:  # the process may have died before it closed its own row
        record_failure_if_running(db_path, record_id, error)
    except Exception:
        logger.warning("web_sync_row_not_closed", source=source_name, exc_info=True)
    return error


def record_stopped_sync(
    project_root: Path,
    sources: list[str],
    message: str,
    started_at: datetime,
    record_id: int | None = None,
) -> None:
    """Record a sync stopped at its limit; each step is best effort and never raises.

    A source the sync already wrote a history entry for (its interrupted run) keeps that entry
    alone; a source with none (the sync was killed, or never reached it) gets one failed entry.
    """
    from dango.utils.activity_log import log_activity
    from dango.utils.sync_history import save_sync_history_entry

    for source in sources:
        try:
            if not _recorded_since(project_root, source, started_at):
                save_sync_history_entry(
                    project_root,
                    source,
                    {
                        "timestamp": started_at.isoformat(),
                        "status": "failed",
                        "duration_seconds": round(_seconds_since(started_at), 2),
                        "rows_processed": 0,
                        "error_message": message,
                    },
                )
        except Exception:
            logger.warning("stopped_sync_history_not_written", source=source, exc_info=True)

    if record_id is not None:
        try:
            from dango.platform.scheduling.history import get_scheduler_db_path
            from dango.platform.scheduling.history_close import record_failure_unless_succeeded

            # a sync that finished just as it was stopped keeps its own success
            record_failure_unless_succeeded(get_scheduler_db_path(project_root), record_id, message)
        except Exception:
            logger.warning("stopped_sync_row_not_closed", record_id=record_id, exc_info=True)

    try:
        log_activity(project_root, "error", ", ".join(sources) or "sync", message)
    except Exception:
        logger.warning("stopped_sync_activity_not_written", exc_info=True)


def _stored_transform_error(project_root: Path, source: str) -> str | None:
    """The dbt failure reason in the newest history entry of *source* (redacted and cut there)."""
    from dango.utils.sync_history import load_sync_history

    try:
        recent = load_sync_history(project_root, source, limit=1)
    except Exception:
        return None
    reason = recent[0].get("transform_error") if recent else None
    return str(reason) if reason else None


def _recorded_since(project_root: Path, source: str, started_at: datetime) -> bool:
    """True when the newest history entry of *source* was written at or after *started_at*."""
    from dango.utils.sync_history import load_sync_history

    recent = load_sync_history(project_root, source, limit=1)
    if not recent:
        return False
    try:
        written = datetime.fromisoformat(str(recent[0].get("timestamp", "")))
    except ValueError:
        return False
    if written.tzinfo is None:
        written = written.replace(tzinfo=timezone.utc)
    return written >= started_at


def _seconds_since(started_at: datetime) -> float:
    return (datetime.now(tz=timezone.utc) - started_at).total_seconds()
