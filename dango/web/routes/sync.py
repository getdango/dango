"""dango/web/routes/sync.py

Source sync trigger endpoint, background sync task, and remote sync trigger API.

Syncs run in a subprocess via sync_process.py — the web server process never
holds the DuckDB write lock, so notebooks and the UI remain responsive.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from dango.auth.audit import AuditEvent, log_auth_event
from dango.auth.models import User
from dango.auth.permissions import require_permission
from dango.ingestion.source_lock import ALREADY_RUNNING_ERROR_TYPE
from dango.logging import get_logger
from dango.platform.scheduling.history import (
    get_execution_record,
    get_scheduler_db_path,
    record_failure,
    record_start,
)
from dango.platform.scheduling.history_close import record_failure_if_running
from dango.platform.sync_deadline import (
    WEB_SYNC_LIMIT_MINUTES,
    finish_if_timed_out,
    web_limit_message,
)
from dango.utils.redact import redact_project_text
from dango.validation import (
    parse_backfill_duration,
    validate_date_string,
    validate_source_name,
)
from dango.web.helpers import (
    append_log_entry,
    get_project_root,
    load_sources_config,
    save_sync_history_entry,
)
from dango.web.models import SyncRequest, SyncResponse, SyncTriggerRequest
from dango.web.routes.websocket import ws_manager

_logger = get_logger(__name__)

#: Seconds between looks at whether a source that refused a sync is free again.
_RERUN_POLL_SECONDS = 15.0

# Sources with a re-run queued (one each, however many syncs were refused)
_pending_reruns: set[str] = set()
_rerun_tasks: set[asyncio.Task[None]] = set()  # kept so a task is not collected while it waits

router = APIRouter(tags=["sync"])


@router.post("/api/sources/{source_name}/sync", response_model=SyncResponse)
async def trigger_sync(
    request: Request,
    source_name: str,
    sync_request: SyncRequest,
    user: User = Depends(require_permission("source.sync")),
) -> SyncResponse:
    """Trigger sync for a specific source.

    Args:
        request: Incoming request (client address for the audit event)
        source_name: Name of the source to sync
        sync_request: Sync parameters (full_refresh, date range)
        user: Authenticated user holding ``source.sync``

    Returns:
        Sync response with status
    """
    source_name = validate_source_name(source_name)
    if sync_request.start_date:
        validate_date_string(sync_request.start_date)
    if sync_request.end_date:
        validate_date_string(sync_request.end_date)

    # Verify source exists
    sources_config = load_sources_config()
    source_exists = any(s.get("name") == source_name for s in sources_config)

    if not source_exists:
        raise HTTPException(status_code=404, detail=f"Source '{source_name}' not found")

    # Start sync in background — use asyncio.create_task so the async
    # coroutine runs on the event loop (WebSocket broadcasts work correctly).
    asyncio.create_task(
        run_sync_task(
            source_name,
            sync_request.full_refresh,
            sync_request.start_date,
            sync_request.end_date,
            allow_empty_replace=sync_request.allow_empty_replace,
        )
    )

    log_auth_event(
        AuditEvent.SYNC_TRIGGERED,
        user_id=user.id,
        email=user.email,
        ip=request.client.host if request.client else None,
        details={
            "sources": [source_name],
            "full_refresh": sync_request.full_refresh,
        },
    )

    return SyncResponse(
        success=True,
        message=f"Sync started for {source_name}",
        source_name=source_name,
        started_at=datetime.now(tz=timezone.utc).isoformat(),
    )


def _source_is_syncing(project_root: Any, source_name: str) -> bool:
    from dango.ingestion.source_lock import source_sync_lock

    with source_sync_lock(project_root, source_name) as busy:
        return busy is not None


async def _rerun_when_free(source_name: str, project_root: Any) -> None:
    """Sync *source_name* once more as soon as the sync that refused it has ended."""
    try:
        await asyncio.sleep(_RERUN_POLL_SECONDS)
        while _source_is_syncing(project_root, source_name):
            await asyncio.sleep(_RERUN_POLL_SECONDS)
    finally:
        _pending_reruns.discard(source_name)
    append_log_entry(
        {
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "level": "info",
            "source": source_name,
            "message": f"Running the queued sync of {source_name}",
        }
    )
    await run_sync_task(source_name, False, None, None, rerun_if_busy=True)


def _queue_rerun(source_name: str, project_root: Any) -> None:
    if source_name in _pending_reruns:
        return
    _pending_reruns.add(source_name)
    task = asyncio.create_task(_rerun_when_free(source_name, project_root))
    _rerun_tasks.add(task)
    task.add_done_callback(_rerun_tasks.discard)
    append_log_entry(
        {
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "level": "warning",
            "source": source_name,
            "message": (
                f"{source_name} was already syncing, so this sync did not run. "
                "It is queued and runs when the current sync ends."
            ),
        }
    )


async def run_sync_task(
    source_name: str,
    full_refresh: bool,
    start_date: str | None,
    end_date: str | None,
    allow_empty_replace: bool | None = None,
    rerun_if_busy: bool = False,
) -> None:
    """Run sync task in a subprocess, polling for status and broadcasting updates.

    With *rerun_if_busy* (a file upload asked for this sync), a plain sync that was refused because
    the source was already syncing is run once more when that sync ends: the file may have arrived
    after that sync listed its files. A Sources page click is not re-run: its refusal says so.
    """
    from dango.platform.sync_process import (
        cleanup_sync_status,
        launch_sync_subprocess,
        poll_sync_status,
    )

    start_time = time.time()
    sync_timestamp = datetime.now(tz=timezone.utc).isoformat()
    project_root = get_project_root()

    # Create execution history record (passed to subprocess to avoid double records)
    db_path = get_scheduler_db_path(project_root)
    record_id = record_start(db_path, "ui", sources=[source_name])

    # Immediate UI feedback (log=False — we write our own entry below)
    await ws_manager.broadcast(
        {
            "event": "sync_started",
            "source": source_name,
            "message": f"Starting sync for {source_name}",
            "timestamp": sync_timestamp,
        },
        log=False,
    )
    append_log_entry(
        {
            "timestamp": sync_timestamp,
            "level": "info",
            "source": source_name,
            "message": f"Starting sync for {source_name}",
        }
    )

    sync_id: str | None = None
    try:
        # Launch subprocess (DbtLock acquired inside subprocess)
        launched_at = datetime.now(tz=timezone.utc)
        process, sync_id, log_path = launch_sync_subprocess(
            project_root=project_root,
            sources=[source_name],
            full_refresh=full_refresh,
            start_date=start_date,
            end_date=end_date,
            source_label="ui",
            record_id=record_id,
            max_lock_wait=300,
            allow_empty_replace=allow_empty_replace,
        )

        # Poll until completion (broadcasts WS events + heartbeat internally)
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

        # Calculate duration
        duration = time.time() - start_time
        error_message = result.get("error") if result else None
        if error_message:
            error_message = redact_project_text(project_root, str(error_message))

        # Sync history is saved by the subprocess (dlt_runner.py run_source).
        # Do NOT save again here — it creates duplicate records.
        # WebSocket broadcasts are handled by poll_sync_status via
        # _broadcast_phase_transition — do NOT broadcast here either,
        # as that creates duplicate sync_completed/sync_failed events.

        # Activity log entries are written by the subprocess (dlt_runner.py
        # run_source → log_activity). Do NOT write again here — it creates
        # duplicate entries in activity.jsonl.

        if not success:
            # the process may have died before it closed its own row
            try:
                record_failure_if_running(db_path, record_id, error_message or "Sync failed")
            except Exception:
                _logger.warning("sync_row_not_closed", source=source_name, exc_info=True)
            # a plain sync refused because the source was already syncing is run once more
            plain = not (full_refresh or start_date or end_date)
            refused = (result or {}).get("error_type") == ALREADY_RUNNING_ERROR_TYPE
            if rerun_if_busy and plain and refused:
                _queue_rerun(source_name, project_root)

        # Cleanup status file
        cleanup_sync_status(project_root, sync_id=sync_id)

    except Exception as e:
        _logger.warning("sync_task_error", source=source_name, error=str(e), exc_info=True)
        error_message = redact_project_text(project_root, str(e))

        duration = time.time() - start_time
        append_log_entry(
            {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "level": "error",
                "source": source_name,
                "message": f"Sync failed: {error_message}",
            }
        )

        # Record execution history failure (subprocess may not have had the chance)
        record_failure(db_path, record_id, error_message)

        history_entry = {
            "timestamp": sync_timestamp,
            "status": "failed",
            "duration_seconds": round(duration, 2),
            "rows_processed": 0,
            "full_refresh": full_refresh,
            "error_message": error_message,
        }
        save_sync_history_entry(source_name, history_entry)

        await ws_manager.broadcast(
            {
                "event": "sync_failed",
                "source": source_name,
                "message": f"Sync failed: {error_message}",
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            },
            log=False,
        )

        # Cleanup status file even on exception
        if sync_id is not None:
            cleanup_sync_status(project_root, sync_id=sync_id)


# ---------------------------------------------------------------------------
# Remote sync trigger API (TASK-040c)
# ---------------------------------------------------------------------------


@router.post("/api/sync/trigger")
async def trigger_manual_sync(
    request: Request,
    body: SyncTriggerRequest,
    user: User = Depends(require_permission("source.sync")),
) -> JSONResponse:
    """Trigger a manual sync for one or more sources with execution history tracking.

    Returns a ``job_id`` that can be polled via ``GET /api/sync/status/{job_id}``.
    """
    project_root = get_project_root()

    # Validate sources exist (sanitize names like trigger_sync does)
    sources_config = load_sources_config()
    known_names = {s.get("name") for s in sources_config}
    validated_sources = []
    for src in body.sources:
        src = validate_source_name(src)
        if src not in known_names:
            return JSONResponse(
                status_code=404,
                content={
                    "error_code": "DANGO-SYNC-001",
                    "message": f"Source {src!r} not found.",
                },
            )
        validated_sources.append(src)

    # Parse backfill duration
    backfill_days: int | None = None
    if body.backfill is not None:
        try:
            backfill_days = parse_backfill_duration(body.backfill)
        except ValueError as exc:
            return JSONResponse(
                status_code=422,
                content={
                    "error_code": "DANGO-SYNC-002",
                    "message": str(exc),
                },
            )

    # Create execution history record (passed to subprocess to avoid double records)
    db_path = get_scheduler_db_path(project_root)
    job_id = record_start(db_path, "manual", sources=validated_sources)

    # Launch background sync via subprocess
    asyncio.create_task(
        _run_manual_sync(
            project_root,
            validated_sources,
            body.full_refresh,
            backfill_days,
            job_id,
            db_path,
            allow_empty_replace=body.allow_empty_replace,
        )
    )

    # Audit log
    log_auth_event(
        AuditEvent.SYNC_TRIGGERED,
        user_id=user.id,
        email=user.email,
        ip=request.client.host if request.client else None,
        details={
            "sources": validated_sources,
            "full_refresh": body.full_refresh,
            "backfill": body.backfill,
            "job_id": job_id,
        },
    )

    return JSONResponse(
        content={
            "job_id": job_id,
            "sources": validated_sources,
            "status": "started",
        },
    )


async def _run_manual_sync(
    project_root: Any,
    source_names: list[str],
    full_refresh: bool,
    backfill_days: int | None,
    record_id: int,
    db_path: Any,
    allow_empty_replace: bool | None = None,
) -> None:
    """Background task that executes a manual sync in a subprocess and records the result."""
    from dango.platform.sync_process import (
        cleanup_sync_status,
        launch_sync_subprocess,
        poll_sync_status,
    )

    sync_id: str | None = None
    try:
        # Pass record_id so subprocess reuses it (avoids double history records)
        launched_at = datetime.now(tz=timezone.utc)
        process, sync_id, log_path = launch_sync_subprocess(
            project_root=project_root,
            sources=source_names,
            full_refresh=full_refresh,
            backfill_days=backfill_days,
            source_label="manual",
            record_id=record_id,
            max_lock_wait=300,
            allow_empty_replace=allow_empty_replace,
        )

        # Use first source name for WS events (manual sync may have multiple)
        display_name = source_names[0] if source_names else "manual"
        success, _result = await poll_sync_status(
            project_root,
            process,
            display_name,
            sync_id=sync_id,
            log_path=log_path,
            sources=source_names,
            max_poll_time=WEB_SYNC_LIMIT_MINUTES * 60,
            timeout_message=web_limit_message(),
        )
        await finish_if_timed_out(
            project_root, process, sync_id, source_names, _result, launched_at, record_id
        )

        # Subprocess records its own completion/failure via record_id for normal
        # exits. Record failure here for cases where the subprocess didn't get
        # the chance (crash, timeout, poller-detected failure).
        if not success:
            error = _result.get("error", "Unknown error") if _result else "Unknown error"
            record_failure(db_path, record_id, redact_project_text(project_root, str(error)))

        cleanup_sync_status(project_root, sync_id=sync_id)
    except Exception as exc:
        _logger.warning("manual_sync_failed", error=str(exc), exc_info=True)
        record_failure(db_path, record_id, redact_project_text(project_root, str(exc)))
        if sync_id is not None:
            cleanup_sync_status(project_root, sync_id=sync_id)


@router.get("/api/sync/status/{record_id}")
async def get_sync_status(
    record_id: int,
    user: User = Depends(require_permission("source.sync")),
) -> JSONResponse:
    """Poll execution status for a manual sync job."""
    project_root = get_project_root()
    db_path = get_scheduler_db_path(project_root)
    record = get_execution_record(db_path, record_id)
    if record is None:
        return JSONResponse(
            status_code=404,
            content={
                "error_code": "DANGO-SYNC-003",
                "message": f"Execution record {record_id} not found.",
            },
        )
    return JSONResponse(content=record)
