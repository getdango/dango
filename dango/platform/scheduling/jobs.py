"""dango/platform/scheduling/jobs.py

Module-level job functions for APScheduler pickle serialization.

APScheduler 3.x serializes job references by module path.  Functions must be
defined at module level (not as methods or lambdas) so they can be pickled
and restored from the SQLite job store across restarts.

Public API:
    configure_jobs(loop, scheduler)  -- set event loop + scheduler service
    run_scheduled_sync(...)          -- sync one or more data sources on schedule
    run_scheduled_dbt(...)           -- run dbt models on schedule
    run_scheduled_script(...)        -- run a Python script in a subprocess on schedule
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime, timezone

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dango.logging import get_logger

if TYPE_CHECKING:
    from dango.config.models import DataSource
    from dango.platform.scheduling.scheduler import SchedulerService

logger = get_logger(__name__)

_event_loop: asyncio.AbstractEventLoop | None = None
_scheduler_service: SchedulerService | None = None
_BROADCAST_TIMEOUT = 5  # seconds to wait for a WebSocket broadcast


def configure_jobs(
    loop: asyncio.AbstractEventLoop,
    scheduler: SchedulerService | None = None,
) -> None:
    """Store the running event loop and scheduler service for async bridging.

    Called once by ``SchedulerService.start()``.
    """
    global _event_loop, _scheduler_service  # noqa: PLW0603
    _event_loop = loop
    _scheduler_service = scheduler
    logger.info("scheduler_jobs_configured")


# ---------------------------------------------------------------------------
# Async bridge helpers
# ---------------------------------------------------------------------------


def _broadcast(message: dict[str, Any]) -> None:
    """Bridge a WebSocket broadcast from the thread-pool to the event loop.

    Silently returns on any error — broadcast failures must never block a job.
    """
    if _event_loop is None:
        return
    try:
        from dango.web.routes.websocket import ws_manager

        future = asyncio.run_coroutine_threadsafe(
            ws_manager.broadcast(message, log=False), _event_loop
        )
        future.result(timeout=_BROADCAST_TIMEOUT)
    except Exception:  # noqa: BLE001
        logger.debug("broadcast_bridge_error", exc_info=True)


def _notify(
    sender: Any,
    *,
    event_type: Any,
    schedule_name: str,
    sources: list[str] | None = None,
    error: str | None = None,
    duration_seconds: float | None = None,
    stale_hours: float | None = None,
    rows_loaded: int | None = None,
    dashboard_url: str | None = None,
) -> None:
    """Bridge a webhook notification (fire-and-forget).  Never raises."""
    try:
        if _event_loop is None or sender is None or not sender.is_configured:
            return
        coro = sender.send(
            event_type=event_type,
            schedule_name=schedule_name,
            sources=sources,
            error=error,
            duration_seconds=duration_seconds,
            stale_hours=stale_hours,
            rows_loaded=rows_loaded,
            dashboard_url=dashboard_url,
        )
        asyncio.run_coroutine_threadsafe(coro, _event_loop)
    except Exception:  # noqa: BLE001
        logger.warning("notify_bridge_error", exc_info=True)


def _ts() -> str:
    """UTC ISO timestamp for broadcast messages."""
    return datetime.now(tz=timezone.utc).isoformat()


def _build_dashboard_url(project_root: Path) -> str | None:
    """Build the dashboard URL, preferring domain over localhost.  Never raises."""
    try:
        from dango.config import ConfigLoader

        loader = ConfigLoader(project_root)
        cloud = loader.load_cloud_config()
        if cloud is not None and cloud.domain:
            return f"https://{cloud.domain}"
        config = loader.load_config()
        return f"http://localhost:{config.platform.port}"
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Source resolution
# ---------------------------------------------------------------------------


def _resolve_sources(project_root: Path, names: list[str]) -> list[DataSource]:
    """Resolve source names to ``DataSource`` objects.  Unknown names are skipped."""
    from dango.config.helpers import load_config

    config = load_config(project_root)
    resolved: list[DataSource] = []
    for name in names:
        source = config.sources.get_source(name)
        if source is None:
            logger.warning("unknown_source_name", source=name)
        else:
            resolved.append(source)
    return resolved


# ---------------------------------------------------------------------------
# Execution history (structlog)
# ---------------------------------------------------------------------------


def _log_execution_event(
    *,
    schedule_name: str,
    job_type: str,
    status: str,
    duration_seconds: float,
    error: str | None = None,
    sources: list[str] | None = None,
) -> None:
    """Log a structured execution record (complements SQLite history)."""
    logger.info(
        "job_execution_recorded",
        schedule_name=schedule_name,
        job_type=job_type,
        status=status,
        duration_seconds=round(duration_seconds, 2),
        error=error,
        sources=sources or [],
    )


# ---------------------------------------------------------------------------
# SQLite history helpers
# ---------------------------------------------------------------------------


def _try_record_start(
    project_root: Path,
    schedule_name: str,
    source_names: list[str] | None = None,
) -> int | None:
    """Attempt to record job start in SQLite history. Returns record_id or None."""
    if _scheduler_service is None:
        return None
    try:
        from dango.platform.scheduling.history import get_scheduler_db_path, record_start

        db_path = get_scheduler_db_path(project_root)
        record_id = record_start(db_path, schedule_name, sources=source_names)
        _scheduler_service.register_execution(f"schedule:{schedule_name}", record_id)
        return record_id
    except Exception:  # noqa: BLE001
        logger.debug("record_start_failed", exc_info=True)
        return None


def _try_finish_record(
    project_root: Path,
    schedule_name: str,
    record_id: int | None,
    finish_func_name: str,
    **kwargs: Any,
) -> None:
    """Attempt to finalize a history record (completion/failure/timeout/cancel)."""
    if record_id is None or _scheduler_service is None:
        return
    try:
        from dango.platform.scheduling import history as hist_mod

        db_path = hist_mod.get_scheduler_db_path(project_root)
        func = getattr(hist_mod, finish_func_name)
        func(db_path, record_id, **kwargs)
        _scheduler_service._running_records.pop(f"schedule:{schedule_name}", None)
    except Exception:  # noqa: BLE001
        logger.debug("record_finish_failed", func=finish_func_name, exc_info=True)


# ---------------------------------------------------------------------------
# Data freshness check
# ---------------------------------------------------------------------------


def _check_freshness(
    project_root: Path,
    schedule_name: str,
    source_names: list[str],
    sender: Any,
) -> None:
    """Check data freshness; notify if any source is stale."""
    try:
        from dango.platform.notifications.webhook import EventType, load_notification_config
        from dango.utils.sync_history import load_sync_history

        notif_config = load_notification_config(project_root)
        if notif_config is None:
            return
        threshold_hours = notif_config.stale_threshold_hours
        now = datetime.now(tz=timezone.utc)

        for source_name in source_names:
            history = load_sync_history(project_root, source_name, limit=1)
            if not history:
                continue
            last = history[0]
            ts_str = last.get("completed_at") or last.get("timestamp", "")
            if not ts_str:
                continue
            # Python 3.10 compat: strip timezone suffix before parsing
            clean = ts_str.replace("+00:00", "").replace("Z", "").replace("+0000", "")
            try:
                completed_at = datetime.fromisoformat(clean).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            age_hours = (now - completed_at).total_seconds() / 3600
            if age_hours > threshold_hours:
                logger.warning(
                    "source_data_stale",
                    source=source_name,
                    age_hours=round(age_hours, 1),
                    threshold_hours=threshold_hours,
                )
                _broadcast(
                    {
                        "event": "sync_stale",
                        "source": source_name,
                        "schedule": schedule_name,
                        "age_hours": round(age_hours, 1),
                        "threshold_hours": threshold_hours,
                        "timestamp": now.isoformat(),
                    }
                )
                _notify(
                    sender,
                    event_type=EventType.SYNC_STALE,
                    schedule_name=schedule_name,
                    sources=[source_name],
                    stale_hours=round(age_hours, 1),
                )
    except Exception:  # noqa: BLE001
        logger.debug("freshness_check_error", exc_info=True)


# ---------------------------------------------------------------------------
# Pending dbt sources — shared state for coalescing
# ---------------------------------------------------------------------------

_PENDING_DBT_FILE = ".dango/state/pending_dbt_sources.json"

#: Seconds the coalesced dbt run waits for the DuckDB writer lock (the wait each scheduled
#: source sync uses for its load).
_DBT_LOCK_WAIT_SECONDS = 300


def _add_pending_dbt_source(project_root: Path, source_name: str) -> None:
    """Atomically add a source to the pending dbt list."""
    path = project_root / _PENDING_DBT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8", newline="\n") as f:
        if sys.platform == "win32":
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            data = json.load(f)
        except (json.JSONDecodeError, ValueError):
            data = []
        if source_name not in data:
            data.append(source_name)
        f.seek(0)
        f.truncate()
        json.dump(data, f)


def _consume_pending_dbt_sources(project_root: Path) -> list[str]:
    """Atomically read and clear the pending dbt sources list."""
    path = project_root / _PENDING_DBT_FILE
    if not path.exists():
        return []
    with open(path, "r+", encoding="utf-8", newline="\n") as f:
        if sys.platform == "win32":
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            data = json.load(f)
        except (json.JSONDecodeError, ValueError):
            data = []
        f.seek(0)
        f.truncate()
        json.dump([], f)
    return list(data)


def _restore_pending_dbt_sources(project_root: Path, sources: list[str]) -> None:
    """Put consumed sources back, ahead of any added meanwhile (de-duplicated).

    Same file and lock as ``_add_pending_dbt_source`` / ``_consume_pending_dbt_sources``.
    """
    path = project_root / _PENDING_DBT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8", newline="\n") as f:
        if sys.platform == "win32":
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            current = json.load(f)
        except (json.JSONDecodeError, ValueError):
            current = []
        merged = list(dict.fromkeys([*sources, *current]))
        f.seek(0)
        f.truncate()
        json.dump(merged, f)


def _put_back_pending_dbt_sources(project_root: Path, sources: list[str]) -> None:
    """Restore consumed sources; a failure here is logged and never replaces the run's outcome."""
    try:
        _restore_pending_dbt_sources(project_root, sources)
    except Exception:
        logger.warning("pending_dbt_sources_restore_failed", sources=sources, exc_info=True)


def _get_coalesce_seconds(project_root: Path) -> int:
    """Read dbt_coalesce_seconds from config."""
    try:
        from dango.config import ConfigLoader

        config = ConfigLoader(project_root).load_config()
        return config.platform.dbt_coalesce_seconds
    except Exception:
        return 10


def _run_dbt_under_lock(project_root: Path, select_criteria: str) -> tuple[bool, str]:
    """Run dbt for ``select_criteria`` holding the dbt lock, Metabase stopped around the write.

    Raises ``DbtLockError`` if the lock is not free within ``_DBT_LOCK_WAIT_SECONDS``.
    """
    from dango.platform.common.metabase_lifecycle import (
        start_metabase_after_writes,
        stop_metabase_for_writes,
    )
    from dango.transformation import run_dbt_models
    from dango.utils.dbt_lock import DbtLock

    metabase_was_stopped = stop_metabase_for_writes(project_root)
    try:
        lock = DbtLock(project_root, source="scheduler", operation="coalesced dbt run")
        try:
            lock.acquire(timeout=_DBT_LOCK_WAIT_SECONDS)
            return run_dbt_models(project_root, select=select_criteria)
        finally:
            lock.release()
    finally:
        if metabase_was_stopped:
            start_metabase_after_writes(project_root)


def _run_coalesced_dbt(project_root: Path) -> bool:
    """Run dbt for all pending sources, plus dbt docs and Metabase refresh.

    dbt runs under the dbt lock. The pending sources are consumed up front; if dbt never got to
    run (lock timeout, exception) they are put back for the next run. A dbt run that completed,
    even with a failure, is not repeated: the failure is logged, and the failed source is queued
    again by its own next sync (restoring it would fail every later run for unrelated sources).

    Returns True if dbt succeeded (or no pending sources), False on failure.
    """
    coalesce_seconds = _get_coalesce_seconds(project_root)
    if coalesce_seconds > 0:
        time.sleep(coalesce_seconds)

    pending = _consume_pending_dbt_sources(project_root)
    if not pending:
        return True

    # Loaded data the models do not show yet. Marked before dbt starts: a process killed from
    # here on has already consumed the list, and the marks are what is left of it.
    try:
        from dango.utils.dbt_status import mark_source_models_stale

        mark_source_models_stale(project_root, pending)
    except Exception:
        logger.debug("mark_stale_before_coalesced_dbt", exc_info=True)

    from dango.exceptions import DbtLockError
    from dango.transformation.docs_locked import generate_dbt_docs_locked
    from dango.utils.activity_log import log_activity as log_activity_fn

    select_criteria = " ".join(f"source:{s}+" for s in pending)
    logger.info("coalesced_dbt_run", sources=pending, select=select_criteria)
    log_activity_fn(
        project_root,
        "info",
        f"dbt:{select_criteria}",
        f"Coalesced dbt starting for sources: {', '.join(pending)}",
    )
    try:
        dbt_success, dbt_output = _run_dbt_under_lock(project_root, select_criteria)
    except DbtLockError as exc:
        reason = str(exc).splitlines()[0] if str(exc) else "dbt lock unavailable"
        log_activity_fn(
            project_root,
            "error",
            f"dbt:{select_criteria}",
            f"Coalesced dbt failed for sources: {', '.join(pending)}. {reason}",
        )
        logger.error("coalesced_dbt_lock_timeout", sources=pending, select=select_criteria)
        _put_back_pending_dbt_sources(project_root, pending)
        return False
    except BaseException:
        _put_back_pending_dbt_sources(project_root, pending)
        raise

    if dbt_success:
        log_activity_fn(
            project_root,
            "success",
            f"dbt:{select_criteria}",
            f"Coalesced dbt completed for sources: {', '.join(pending)}",
        )
        # Generate docs and refresh Metabase (mirrors run_sync post-dbt steps)
        generate_dbt_docs_locked(project_root, source="scheduler")
        try:
            from dango.visualization.metabase import (
                refresh_metabase_connection,
                sync_metabase_schema,
            )

            mb_ok, _mb_err, mb_session_id = refresh_metabase_connection(project_root)
            if mb_ok:
                sync_metabase_schema(project_root, existing_session_id=mb_session_id)
        except Exception:
            logger.warning("metabase_refresh_after_coalesced_dbt_failed", exc_info=True)
    else:
        from dango.transformation.failure_report import reason_line

        reason = reason_line(project_root, dbt_output)
        log_activity_fn(
            project_root,
            "error",
            f"dbt:{select_criteria}",
            f"Coalesced dbt failed for sources: {', '.join(pending)}. {reason}",
        )
        logger.error(
            "coalesced_dbt_run_failed", sources=pending, select=select_criteria, reason=reason
        )

    return dbt_success


# ---------------------------------------------------------------------------
# Main job functions
# ---------------------------------------------------------------------------


def run_scheduled_sync(schedule_name: str, sources: list[str], **kwargs: Any) -> None:
    """Run a scheduled data sync for the given sources.

    Called by APScheduler from a thread-pool executor.  When the scheduler
    service is available, delegates to ``run_with_resilience`` for retry and
    cancellation support. The time limit (``_timeout_minutes``) is enforced by the
    job itself (``sync_deadline``), never by an exception injected into this thread.

    Sources are synced individually with cancellation checks between each source.
    dbt is coalesced after all sources complete.

    Args:
        schedule_name: Human-readable schedule identifier.
        sources: List of source names to sync.
        **kwargs: Must include ``project_root`` (str).
    """
    if _scheduler_service is not None:
        from dango.platform.scheduling.resilience import ResilienceConfig, run_with_resilience

        job_id = f"schedule:{schedule_name}"
        cfg = ResilienceConfig(timeout_minutes=_schedule_limit_minutes(kwargs))

        run_with_resilience(
            _run_scheduled_sync_impl,
            schedule_name,
            sources,
            scheduler_service=_scheduler_service,
            job_id=job_id,
            resilience=cfg,
            inject_timeout=False,
            **kwargs,
        )
        return

    return _run_scheduled_sync_impl(schedule_name, sources, **kwargs)


def _schedule_limit_minutes(kwargs: dict[str, Any]) -> int:
    """The schedule's ``timeout_minutes`` (stored in the job's kwargs), else the default."""
    from dango.platform.sync_deadline import DEFAULT_SCHEDULE_LIMIT_MINUTES

    value = kwargs.get("_timeout_minutes")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_SCHEDULE_LIMIT_MINUTES


def _run_scheduled_sync_impl(schedule_name: str, sources: list[str], **kwargs: Any) -> None:
    """Implementation of ``run_scheduled_sync`` — extracted so the resilience
    wrapper can re-invoke on retry without re-entering the outer dispatch.

    The job's deadline is its start plus the schedule's limit: each source sync is polled
    with the time left and, past it, stopped with everything it started
    (``sync_deadline.finish_timed_out``); no source starts after it. The job is then recorded
    as timed out. The sync subprocesses write no execution row: the job's row is the only one.
    """
    project_root = Path(kwargs.get("project_root", "."))
    full_refresh = bool(kwargs.get("full_refresh", False))
    skip_dbt = bool(kwargs.get("skip_dbt", False))
    t0 = time.monotonic()
    limit_minutes = _schedule_limit_minutes(kwargs)
    deadline = t0 + limit_minutes * 60

    from dango.exceptions import JobCancelledError, JobTimeoutError
    from dango.platform.notifications.webhook import (
        EventType,
        WebhookSender,
        load_notification_config,
    )
    from dango.platform.sync_deadline import finish_timed_out, schedule_limit_message
    from dango.platform.sync_process import (
        cleanup_sync_status,
        launch_sync_subprocess,
        poll_sync_status_blocking,
    )
    from dango.platform.sync_stop import stop_sync_process
    from dango.transformation.failure_report import exception_line
    from dango.utils.activity_log import log_activity

    sender = WebhookSender(load_notification_config(project_root))
    limit_text = schedule_limit_message(limit_minutes)
    source_names = list(sources)

    record_id: int | None = None
    sync_id: str | None = None

    try:
        resolved = _resolve_sources(project_root, source_names)
        if not resolved:
            elapsed = time.monotonic() - t0
            logger.warning("no_sources_resolved", schedule=schedule_name, names=source_names)
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="sync",
                status="no_sources",
                duration_seconds=elapsed,
                sources=source_names,
            )
            return

        record_id = _try_record_start(project_root, schedule_name, source_names)

        log_activity(
            project_root,
            "info",
            f"schedule:{schedule_name}",
            f"Scheduled sync starting: {', '.join(source_names)}",
        )

        _broadcast(
            {
                "event": "sync_started",
                "schedule": schedule_name,
                "sources": source_names,
                "timestamp": _ts(),
            }
        )

        job_id = f"schedule:{schedule_name}"
        total_rows = 0
        succeeded_sources: list[str] = []
        failed_source_errors: dict[str, str] = {}
        failed_source_error_types: dict[str, str | None] = {}

        # Sync each source in a subprocess with skip_dbt=True
        # (dbt coalesced after all sources)
        for src in resolved:
            if _scheduler_service is not None and _scheduler_service.is_cancelled(job_id):
                raise JobCancelledError(f"Sync cancelled between sources for {schedule_name}")
            time_left = deadline - time.monotonic()
            if time_left <= 0:
                raise JobTimeoutError(limit_text)

            started_at = datetime.now(tz=timezone.utc)
            process, sync_id, log_path = launch_sync_subprocess(
                project_root,
                sources=[src.name],
                full_refresh=full_refresh,
                skip_dbt=True,
                source_label="scheduler",
                max_lock_wait=_DBT_LOCK_WAIT_SECONDS,
                record_execution=False,
            )

            success, _result = False, None
            try:
                success, _result = poll_sync_status_blocking(
                    project_root,
                    process,
                    source_name=src.name,
                    sync_id=sync_id,
                    broadcast_fn=_broadcast,
                    log_path=log_path,
                    sources=[src.name],
                    max_poll_time=time_left,
                    timeout_message=limit_text,
                )
            finally:
                # A sync that did not complete (limit, cancel, error, failure) must have
                # ended before the job goes on or records its own outcome
                if not success:
                    if _result is not None and _result.get("timed_out"):
                        finish_timed_out(
                            project_root, process, sync_id, [src.name], limit_text, started_at
                        )
                    else:
                        stop_sync_process(
                            project_root, process, sync_id, reported=_result is not None
                        )
            if _result is not None and _result.get("timed_out"):
                raise JobTimeoutError(limit_text)

            if not success:
                error_msg = (
                    _result.get("error", "Unknown error") if _result else "Subprocess failed"
                )
                failed_source_errors[src.name] = error_msg
                failed_source_error_types[src.name] = _result.get("error_type") if _result else None
                log_activity(project_root, "error", src.name, f"Scheduled sync failed: {error_msg}")
                logger.warning(
                    "scheduled_source_sync_failed",
                    schedule=schedule_name,
                    source=src.name,
                    error=error_msg,
                )
                cleanup_sync_status(project_root, sync_id=sync_id)
                continue

            succeeded_sources.append(src.name)

            # Accumulate rows_loaded from subprocess result
            src_rows = 0
            if _result and isinstance(_result, dict):
                src_rows = _result.get("rows_loaded", 0)
                total_rows += src_rows

            if not skip_dbt:
                _add_pending_dbt_source(project_root, src.name)
            cleanup_sync_status(project_root, sync_id=sync_id)

        # If all sources failed, record failure and return early
        if not succeeded_sources:
            combined_error = "; ".join(f"{n}: {e}" for n, e in failed_source_errors.items())
            elapsed = time.monotonic() - t0
            log_activity(
                project_root,
                "error",
                f"schedule:{schedule_name}",
                f"All sources failed: {combined_error}",
            )
            # Mark downstream dbt models as stale
            try:
                from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE
                from dango.ingestion.source_lock import ALREADY_RUNNING_ERROR_TYPE
                from dango.utils.dbt_status import mark_source_models_stale

                # these failures changed nothing: the models are not stale because of them
                untouched = (EMPTY_REPLACE_PROTECTION_ERROR_TYPE, ALREADY_RUNNING_ERROR_TYPE)
                stale_candidates = [
                    n
                    for n in failed_source_errors
                    if failed_source_error_types.get(n) not in untouched
                ]
                mark_source_models_stale(project_root, stale_candidates)
            except Exception:  # noqa: BLE001
                logger.debug("mark_stale_after_all_failed", exc_info=True)
            _try_finish_record(
                project_root, schedule_name, record_id, "record_failure", error=combined_error
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="sync",
                status="failed",
                duration_seconds=elapsed,
                error=combined_error,
                sources=source_names,
            )
            _broadcast(
                {
                    "event": "sync_failed",
                    "schedule": schedule_name,
                    "sources": source_names,
                    "error": combined_error,
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_FAILED,
                schedule_name=schedule_name,
                sources=source_names,
                error=combined_error,
                duration_seconds=round(elapsed, 2),
            )
            return

        # Build combined error string for partial source failures
        source_error: str | None = None
        if failed_source_errors:
            source_error = "; ".join(f"{n}: {e}" for n, e in failed_source_errors.items())
            # Mark downstream dbt models as stale for failed sources
            try:
                from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE
                from dango.ingestion.source_lock import ALREADY_RUNNING_ERROR_TYPE
                from dango.utils.dbt_status import mark_source_models_stale

                # these failures changed nothing: the models are not stale because of them
                untouched = (EMPTY_REPLACE_PROTECTION_ERROR_TYPE, ALREADY_RUNNING_ERROR_TYPE)
                stale_candidates = [
                    n
                    for n in failed_source_errors
                    if failed_source_error_types.get(n) not in untouched
                ]
                mark_source_models_stale(project_root, stale_candidates)
            except Exception:  # noqa: BLE001
                logger.debug("mark_stale_after_partial_failure", exc_info=True)

        _broadcast(
            {
                "event": "sync_data_loaded",
                "schedule": schedule_name,
                "sources": source_names,
                "succeeded_sources": succeeded_sources,
                "timestamp": _ts(),
            }
        )

        # Run coalesced dbt (waits for coalesce window, merges pending sources)
        transform_error: str | None = None
        if not skip_dbt:
            dbt_ok = _run_coalesced_dbt(project_root)

            if not dbt_ok:
                transform_error = "Coalesced dbt run failed after sync"
                _broadcast(
                    {
                        "event": "dbt_run_all_failed",
                        "schedule": schedule_name,
                        "sources": source_names,
                        "message": transform_error,
                        "timestamp": _ts(),
                    }
                )
                # Record transform_error in sync history (mirrors dlt_runner behavior)
                try:
                    from dango.utils.sync_history import update_last_sync_entry

                    for src_name in source_names:
                        update_last_sync_entry(
                            project_root, src_name, {"transform_error": transform_error}
                        )
                except Exception:  # noqa: BLE001
                    logger.debug("transform_error_history_update_failed", exc_info=True)

        elapsed = time.monotonic() - t0

        dashboard_url = _build_dashboard_url(project_root)

        # Determine overall status: failed (dbt or partial), completed
        overall_error: str | None = transform_error or source_error
        if overall_error:
            # Combine both errors when present
            if transform_error and source_error:
                overall_error = f"{source_error}; {transform_error}"

            log_activity(
                project_root,
                "error",
                f"schedule:{schedule_name}",
                f"Partial failure: {overall_error}",
            )
            _try_finish_record(
                project_root, schedule_name, record_id, "record_failure", error=overall_error
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="sync",
                status="failed",
                duration_seconds=elapsed,
                error=overall_error,
                sources=source_names,
            )
            _broadcast(
                {
                    "event": "sync_failed",
                    "schedule": schedule_name,
                    "sources": source_names,
                    "error": overall_error,
                    "failed_sources": list(failed_source_errors.keys()),
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_FAILED,
                schedule_name=schedule_name,
                sources=source_names,
                error=overall_error,
                duration_seconds=round(elapsed, 2),
            )
        else:
            log_activity(
                project_root,
                "success",
                f"schedule:{schedule_name}",
                f"Completed: {total_rows} rows in the tables this sync loaded ({round(elapsed, 1)}s)",
            )
            _try_finish_record(project_root, schedule_name, record_id, "record_completion")
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="sync",
                status="completed",
                duration_seconds=elapsed,
                sources=source_names,
            )
            _broadcast(
                {
                    "event": "sync_completed",
                    "schedule": schedule_name,
                    "sources": source_names,
                    "source": source_names[0] if len(source_names) == 1 else schedule_name,
                    "duration_seconds": round(elapsed, 2),
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_COMPLETED,
                schedule_name=schedule_name,
                sources=source_names,
                duration_seconds=round(elapsed, 2),
                rows_loaded=total_rows,
                dashboard_url=dashboard_url,
            )
            _check_freshness(project_root, schedule_name, source_names, sender)

    except JobTimeoutError:
        elapsed = time.monotonic() - t0
        log_activity(project_root, "error", f"schedule:{schedule_name}", "Sync timed out")
        _try_finish_record(project_root, schedule_name, record_id, "record_timeout")
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="sync",
            status="timeout",
            duration_seconds=elapsed,
            error="Job timed out",
            sources=source_names,
        )
        _broadcast(
            {
                "event": "sync_failed",
                "schedule": schedule_name,
                "sources": source_names,
                "error": "Job timed out",
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            sources=source_names,
            error="Job timed out",
            duration_seconds=elapsed,
        )

    except (KeyboardInterrupt, SystemExit):
        # A stop signal passes the handlers above: close what this run opened, then let it go on
        log_activity(project_root, "warning", f"schedule:{schedule_name}", "Sync stopped")
        _try_finish_record(project_root, schedule_name, record_id, "record_cancellation")
        if sync_id is not None:
            cleanup_sync_status(project_root, sync_id=sync_id)
        raise

    except JobCancelledError:
        elapsed = time.monotonic() - t0
        log_activity(project_root, "warning", f"schedule:{schedule_name}", "Sync cancelled")
        _try_finish_record(project_root, schedule_name, record_id, "record_cancellation")
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="sync",
            status="cancelled",
            duration_seconds=elapsed,
            error="Job cancelled",
            sources=source_names,
        )
        _broadcast(
            {
                "event": "sync_failed",
                "schedule": schedule_name,
                "sources": source_names,
                "error": "Job cancelled",
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            sources=source_names,
            error="Job cancelled",
            duration_seconds=elapsed,
        )

    except Exception as exc:  # noqa: BLE001
        elapsed = time.monotonic() - t0
        error_msg = exception_line(project_root, exc)  # redacted, one line, bounded
        log_activity(
            project_root, "error", f"schedule:{schedule_name}", f"Sync failed: {error_msg}"
        )
        logger.error(
            "scheduled_sync_failed",
            schedule=schedule_name,
            sources=source_names,
            error=error_msg,
            exc_info=True,
        )
        _try_finish_record(
            project_root, schedule_name, record_id, "record_failure", error=error_msg
        )
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="sync",
            status="failed",
            duration_seconds=elapsed,
            error=error_msg,
            sources=source_names,
        )
        _broadcast(
            {
                "event": "sync_failed",
                "schedule": schedule_name,
                "sources": source_names,
                "error": error_msg,
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            sources=source_names,
            error=error_msg,
            duration_seconds=elapsed,
        )


def run_scheduled_dbt(
    schedule_name: str,
    dbt_command: str | None = None,
    **kwargs: Any,
) -> None:
    """Run a scheduled dbt transformation.

    Called by APScheduler from a thread-pool executor.  When the scheduler
    service is available, delegates to ``run_with_resilience`` for retry,
    timeout, and cancellation support.

    Args:
        schedule_name: Human-readable schedule identifier.
        dbt_command: dbt selection criteria.  ``None`` runs all models.
        **kwargs: Must include ``project_root`` (str).
    """
    if _scheduler_service is not None:
        from dango.platform.scheduling.resilience import ResilienceConfig, run_with_resilience

        job_id = f"schedule:{schedule_name}"
        timeout = kwargs.pop("_timeout_minutes", None)
        cfg = ResilienceConfig(timeout_minutes=timeout if timeout is not None else 60)

        run_with_resilience(
            _run_scheduled_dbt_impl,
            schedule_name,
            dbt_command,
            scheduler_service=_scheduler_service,
            job_id=job_id,
            resilience=cfg,
            **kwargs,
        )
        return

    return _run_scheduled_dbt_impl(schedule_name, dbt_command, **kwargs)


def _run_scheduled_dbt_impl(
    schedule_name: str,
    dbt_command: str | None = None,
    **kwargs: Any,
) -> None:
    """Implementation of ``run_scheduled_dbt`` — extracted so the resilience
    wrapper can re-invoke on retry without re-entering the outer dispatch.
    """
    project_root = Path(kwargs.get("project_root", "."))
    t0 = time.monotonic()

    from dango.exceptions import DbtLockError, JobCancelledError, JobTimeoutError
    from dango.platform.notifications.webhook import (
        EventType,
        WebhookSender,
        load_notification_config,
    )
    from dango.transformation.failure_report import exception_line, reason_line
    from dango.utils.activity_log import log_activity
    from dango.utils.dbt_lock import DbtLock

    sender = WebhookSender(load_notification_config(project_root))
    lock = DbtLock(project_root, source="scheduler", operation=f"dbt:{schedule_name}")
    dbt_label = f"dbt:{dbt_command}" if dbt_command else "dbt:all"

    record_id: int | None = None

    try:
        try:
            lock.acquire(timeout=60)
        except DbtLockError:
            elapsed = time.monotonic() - t0
            logger.warning(
                "scheduler_lock_timeout",
                schedule=schedule_name,
                dbt_command=dbt_command,
                timeout_seconds=60,
            )
            _broadcast(
                {
                    "event": "job_queued",
                    "schedule": schedule_name,
                    "message": "Lock unavailable after 60s wait",
                    "timestamp": _ts(),
                }
            )
            _broadcast(
                {
                    "event": "dbt_failed",
                    "schedule": schedule_name,
                    "error": "Could not acquire lock",
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_FAILED,
                schedule_name=schedule_name,
                error="Could not acquire lock",
                duration_seconds=elapsed,
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="dbt",
                status="lock_failed",
                duration_seconds=elapsed,
                error="Lock contention",
            )
            return

        record_id = _try_record_start(project_root, schedule_name, source_names=None)

        log_activity(
            project_root,
            "info",
            dbt_label,
            f"Scheduled dbt run starting ({schedule_name})",
        )

        _broadcast(
            {
                "event": "dbt_started",
                "schedule": schedule_name,
                "dbt_command": dbt_command,
                "timestamp": _ts(),
            }
        )

        from dango.transformation import run_dbt_models

        success, output = run_dbt_models(project_root, select=dbt_command)
        elapsed = time.monotonic() - t0

        dbt_dashboard_url = _build_dashboard_url(project_root)

        if success:
            log_activity(
                project_root,
                "success",
                dbt_label,
                f"Scheduled dbt completed ({round(elapsed, 1)}s)",
            )
            _try_finish_record(project_root, schedule_name, record_id, "record_completion")
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="dbt",
                status="completed",
                duration_seconds=elapsed,
            )
            _broadcast(
                {
                    "event": "dbt_completed",
                    "schedule": schedule_name,
                    "duration_seconds": round(elapsed, 2),
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_COMPLETED,
                schedule_name=schedule_name,
                duration_seconds=round(elapsed, 2),
                dashboard_url=dbt_dashboard_url,
            )
        else:
            # every sink gets the one redacted, bounded reason line, never dbt's raw output
            reason = reason_line(project_root, output)
            log_activity(
                project_root,
                "error",
                dbt_label,
                f"Scheduled dbt failed: {reason}",
            )
            _try_finish_record(
                project_root, schedule_name, record_id, "record_failure", error=reason
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="dbt",
                status="failed",
                duration_seconds=elapsed,
                error=reason,
            )
            _broadcast(
                {
                    "event": "dbt_failed",
                    "schedule": schedule_name,
                    "error": reason,
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_FAILED,
                schedule_name=schedule_name,
                error=reason,
                duration_seconds=elapsed,
            )

    except JobTimeoutError:
        elapsed = time.monotonic() - t0
        log_activity(project_root, "error", dbt_label, "Scheduled dbt timed out")
        _try_finish_record(project_root, schedule_name, record_id, "record_timeout")
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="dbt",
            status="timeout",
            duration_seconds=elapsed,
            error="Job timed out",
        )
        _broadcast(
            {
                "event": "dbt_failed",
                "schedule": schedule_name,
                "error": "Job timed out",
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            error="Job timed out",
            duration_seconds=elapsed,
        )

    except JobCancelledError:
        elapsed = time.monotonic() - t0
        log_activity(project_root, "warning", dbt_label, "Scheduled dbt cancelled")
        _try_finish_record(project_root, schedule_name, record_id, "record_cancellation")
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="dbt",
            status="cancelled",
            duration_seconds=elapsed,
            error="Job cancelled",
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            error="Job cancelled",
            duration_seconds=elapsed,
        )

    except Exception as exc:  # noqa: BLE001
        elapsed = time.monotonic() - t0
        error_msg = exception_line(project_root, exc)  # redacted, one line, bounded
        log_activity(project_root, "error", dbt_label, f"Scheduled dbt failed: {error_msg}")
        logger.error(
            "scheduled_dbt_failed",
            schedule=schedule_name,
            dbt_command=dbt_command,
            error=error_msg,
            exc_info=True,
        )
        _try_finish_record(
            project_root, schedule_name, record_id, "record_failure", error=error_msg
        )
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="dbt",
            status="failed",
            duration_seconds=elapsed,
            error=error_msg,
        )
        _broadcast(
            {
                "event": "dbt_failed",
                "schedule": schedule_name,
                "error": error_msg,
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            error=error_msg,
            duration_seconds=elapsed,
        )
    finally:
        lock.release()


def _write_script_logs(
    project_root: Path,
    script_path: str,
    schedule_name: str,
    stdout: str | None,
    stderr: str | None,
    exit_code: int | None,
    duration_seconds: float,
    status: str,
    run_id: str,
    started_at: datetime,
    error: str | None = None,
    unisolated: bool = False,
) -> None:
    """Write script stdout, stderr, and metadata to log files. Never raises."""
    import json as _json

    try:
        # Log dir keyed by run_id (not script name + timestamp) so it matches
        # what the web layer's log viewer reads: _get_log_dir()/{run_id}, i.e.
        # .dango/logs/scripts/runs/{run_id}. Do not import scripts_helpers here
        # to keep the platform layer independent of the web layer.
        log_dir = project_root / ".dango" / "logs" / "scripts" / "runs" / run_id
        log_dir.mkdir(parents=True, exist_ok=True)

        _MAX = 1_048_576  # 1 MB
        stdout_str = stdout or ""
        stderr_str = stderr or ""
        if len(stdout_str) > _MAX:
            stdout_str = stdout_str[:_MAX] + "\n\n[TRUNCATED at 1MB]"
        if len(stderr_str) > _MAX:
            stderr_str = stderr_str[:_MAX] + "\n\n[TRUNCATED at 1MB]"

        (log_dir / "stdout.txt").write_text(
            stdout_str, encoding="utf-8", errors="replace", newline="\n"
        )
        (log_dir / "stderr.txt").write_text(
            stderr_str, encoding="utf-8", errors="replace", newline="\n"
        )

        meta: dict[str, Any] = {
            "run_id": run_id,
            "script_name": script_path,
            "schedule_name": schedule_name,
            "started_at": started_at.isoformat(),
            "finished_at": datetime.now(tz=timezone.utc).isoformat(),
            "duration_seconds": round(duration_seconds, 1),
            "exit_code": exit_code if exit_code is not None else -1,
            "status": status,
            "error": error,
            **({"unisolated": True} if unisolated else {}),
        }
        (log_dir / "meta.json").write_text(_json.dumps(meta), encoding="utf-8", newline="\n")

        # Also append to .jsonl history so the scripts UI can show last_run.
        # Path mirrors _get_history_file() in dango.web.routes.scripts_helpers —
        # do not import from web routes to keep platform layer independent.
        safe_name = script_path.replace("/", "__").replace("\\", "__")
        history_file = project_root / ".dango" / "logs" / "scripts" / f"{safe_name}.jsonl"
        with open(history_file, "a", encoding="utf-8", newline="\n") as _fh:
            _fh.write(_json.dumps(meta) + "\n")
    except Exception:  # noqa: BLE001
        logger.debug("script_log_write_failed", script=script_path, exc_info=True)


def _redact_error(project_root: Path, text: str) -> str:
    """Mask known secret values and secret-looking patterns in a script's error text.

    The text reaches the run history and the schedule record, the WebSocket event, notifications and
    the Scripts API, all readable by roles that must not see credentials, so it is redacted once,
    where it is built.
    """
    from dango.utils.redact import load_secret_values, redact_text

    return redact_text(text, load_secret_values(project_root))


def run_scheduled_script(
    schedule_name: str,
    script_path: str | None = None,
    **kwargs: Any,
) -> None:
    """Run a scheduled Python script in a subprocess.

    Called by APScheduler from a thread-pool executor.  Launches the script
    via ``sys.executable`` with ``DANGO_PROJECT_ROOT`` env var set, captures
    stdout/stderr, and records execution history + broadcasts.

    Args:
        schedule_name: Human-readable schedule identifier.
        script_path: Relative path to script in ``scripts/`` directory.
        **kwargs: Must include ``project_root`` (str).
    """
    import uuid

    project_root = Path(kwargs.get("project_root", "."))
    t0 = time.monotonic()
    run_id = str(uuid.uuid4())
    started_at = datetime.now(tz=timezone.utc)

    from dango.exceptions import JobCancelledError, JobTimeoutError
    from dango.platform.notifications.webhook import (
        EventType,
        WebhookSender,
        load_notification_config,
    )
    from dango.utils.activity_log import log_activity

    sender = WebhookSender(load_notification_config(project_root))
    script_label = f"script:{script_path or schedule_name}"
    configured_timeout = kwargs.get("_timeout_minutes")
    if configured_timeout is None:
        configured_timeout = kwargs.get("timeout_minutes")
    timeout_minutes = int(configured_timeout if configured_timeout is not None else 30)

    record_id: int | None = None
    started: Any = None  # set once the script launched; later exits then carry its isolation label

    try:
        # Resolve and validate script path
        scripts_dir = (project_root / "scripts").resolve()
        if not script_path:
            elapsed = time.monotonic() - t0
            logger.warning(
                "script_path_missing",
                schedule=schedule_name,
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="script",
                status="failed",
                duration_seconds=elapsed,
                error="No script_path configured",
            )
            _broadcast(
                {
                    "event": "script_failed",
                    "schedule": schedule_name,
                    "error": "No script_path configured",
                    "timestamp": _ts(),
                }
            )
            return

        script_full = (scripts_dir / script_path).resolve()

        # Belt-and-suspenders path traversal check
        if not script_full.is_relative_to(scripts_dir):
            elapsed = time.monotonic() - t0
            logger.warning(
                "script_path_invalid",
                schedule=schedule_name,
                path=script_path,
            )
            log_activity(
                project_root,
                "error",
                script_label,
                f"Invalid script path: {script_path}",
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="script",
                status="failed",
                duration_seconds=elapsed,
                error=f"Invalid script path: {script_path}",
            )
            _broadcast(
                {
                    "event": "script_failed",
                    "schedule": schedule_name,
                    "script_path": script_path,
                    "error": f"Invalid script path: {script_path}",
                    "timestamp": _ts(),
                }
            )
            return

        if not script_full.exists():
            elapsed = time.monotonic() - t0
            logger.warning(
                "script_not_found",
                schedule=schedule_name,
                path=script_path,
            )
            log_activity(
                project_root,
                "error",
                script_label,
                f"Script not found: {script_path}",
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="script",
                status="failed",
                duration_seconds=elapsed,
                error=f"Script not found: {script_path}",
            )
            _broadcast(
                {
                    "event": "script_failed",
                    "schedule": schedule_name,
                    "script_path": script_path,
                    "error": f"Script not found: {script_path}",
                    "timestamp": _ts(),
                }
            )
            return

        record_id = _try_record_start(project_root, schedule_name, source_names=None)

        log_activity(
            project_root,
            "info",
            script_label,
            f"Scheduled script starting ({schedule_name})",
        )

        _broadcast(
            {
                "event": "script_started",
                "schedule": schedule_name,
                "script_path": script_path,
                "timestamp": _ts(),
            }
        )

        # Check cancellation before launching subprocess
        job_id = f"schedule:{schedule_name}"
        if _scheduler_service is not None and _scheduler_service.is_cancelled(job_id):
            raise JobCancelledError(f"Script cancelled before launch for {schedule_name}")

        # Launch subprocess
        _script_timeout = max(timeout_minutes * 60, 60)  # minimum 60s
        from dango.platform import script_launch

        started = script_launch.start_script(
            project_root,
            script_path,
            script_full,
            log=lambda m: log_activity(project_root, "warning", script_label, m),
        )
        proc = started.proc
        stdout, stderr, timed_out = script_launch.communicate_with_timeout(proc, _script_timeout)
        if timed_out:
            elapsed = time.monotonic() - t0
            _write_script_logs(
                project_root,
                script_path,
                schedule_name,
                stdout,
                stderr,
                proc.returncode,
                elapsed,
                "timeout",
                run_id,
                started_at,
                error=f"Script timed out after {_script_timeout}s",
                unisolated=started.unisolated,
            )
            log_activity(project_root, "error", script_label, "Scheduled script timed out")
            _try_finish_record(project_root, schedule_name, record_id, "record_timeout")
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="script",
                status="timeout",
                duration_seconds=elapsed,
                error="Script timed out",
            )
            _broadcast(
                {
                    "event": "script_failed",
                    "schedule": schedule_name,
                    "script_path": script_path,
                    "error": "Script timed out",
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_FAILED,
                schedule_name=schedule_name,
                error="Script timed out",
                duration_seconds=round(elapsed, 2),
            )
            return

        elapsed = time.monotonic() - t0
        exit_code = proc.returncode if proc.returncode is not None else -1
        error_msg = (
            None
            if exit_code == 0
            else _redact_error(
                project_root,
                stderr.strip() if stderr and stderr.strip() else f"Exit code: {exit_code}",
            )
        )

        _write_script_logs(
            project_root,
            script_path,
            schedule_name,
            stdout,
            stderr,
            exit_code,
            elapsed,
            "success" if exit_code == 0 else "failed",
            run_id,
            started_at,
            error=error_msg,
            unisolated=started.unisolated,
        )

        if exit_code == 0:
            log_activity(
                project_root,
                "success",
                script_label,
                f"Scheduled script completed ({round(elapsed, 1)}s)",
            )
            _try_finish_record(project_root, schedule_name, record_id, "record_completion")
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="script",
                status="completed",
                duration_seconds=elapsed,
            )
            _broadcast(
                {
                    "event": "script_completed",
                    "schedule": schedule_name,
                    "script_path": script_path,
                    "duration_seconds": round(elapsed, 2),
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_COMPLETED,
                schedule_name=schedule_name,
                duration_seconds=round(elapsed, 2),
                dashboard_url=_build_dashboard_url(project_root),
            )
        else:
            log_activity(
                project_root,
                "error",
                script_label,
                f"Scheduled script failed: {error_msg}",
            )
            _try_finish_record(
                project_root,
                schedule_name,
                record_id,
                "record_failure",
                error=error_msg,
            )
            _log_execution_event(
                schedule_name=schedule_name,
                job_type="script",
                status="failed",
                duration_seconds=elapsed,
                error=error_msg,
            )
            _broadcast(
                {
                    "event": "script_failed",
                    "schedule": schedule_name,
                    "script_path": script_path,
                    "error": error_msg,
                    "timestamp": _ts(),
                }
            )
            _notify(
                sender,
                event_type=EventType.SYNC_FAILED,
                schedule_name=schedule_name,
                error=error_msg,
                duration_seconds=round(elapsed, 2),
            )

    # Not reachable via SCRIPT schedules today (they aren't wrapped in
    # run_with_resilience(), unlike run_scheduled_sync/run_scheduled_dbt), so this
    # branch only fires if a future caller starts injecting JobTimeoutError. Kept
    # for parity with the sync/dbt handlers so history writing doesn't have to be
    # re-added later.
    except JobTimeoutError as exc:
        elapsed = time.monotonic() - t0
        if script_path:
            _write_script_logs(
                project_root,
                script_path,
                schedule_name,
                stdout="",
                stderr="",
                exit_code=-1,
                duration_seconds=elapsed,
                status="timeout",
                run_id=run_id,
                started_at=started_at,
                error=_redact_error(project_root, str(exc)) or "Job timed out (APScheduler limit)",
                unisolated=bool(started and started.unisolated),
            )
        log_activity(project_root, "error", script_label, "Scheduled script timed out")
        _try_finish_record(project_root, schedule_name, record_id, "record_timeout")
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="script",
            status="timeout",
            duration_seconds=elapsed,
            error="Job timed out",
        )
        _broadcast(
            {
                "event": "script_failed",
                "schedule": schedule_name,
                "error": "Job timed out",
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            error="Job timed out",
            duration_seconds=elapsed,
        )

    except JobCancelledError as exc:
        elapsed = time.monotonic() - t0
        if script_path:
            _write_script_logs(
                project_root,
                script_path,
                schedule_name,
                stdout="",
                stderr="",
                exit_code=-1,
                duration_seconds=elapsed,
                status="cancelled",
                run_id=run_id,
                started_at=started_at,
                error=_redact_error(project_root, str(exc)) or "Script run was cancelled",
                unisolated=bool(started and started.unisolated),
            )
        log_activity(project_root, "warning", script_label, "Scheduled script cancelled")
        _try_finish_record(project_root, schedule_name, record_id, "record_cancellation")
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="script",
            status="cancelled",
            duration_seconds=elapsed,
            error="Job cancelled",
        )
        _broadcast(
            {
                "event": "script_failed",
                "schedule": schedule_name,
                "error": "Job cancelled",
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            error="Job cancelled",
            duration_seconds=elapsed,
        )

    except Exception as exc:  # noqa: BLE001
        elapsed = time.monotonic() - t0
        error_msg = _redact_error(project_root, str(exc))
        if script_path:
            _write_script_logs(
                project_root,
                script_path,
                schedule_name,
                stdout="",
                stderr="",
                exit_code=-1,
                duration_seconds=elapsed,
                status="failed",
                run_id=run_id,
                started_at=started_at,
                error=error_msg,
                unisolated=bool(started and started.unisolated),
            )
        log_activity(
            project_root,
            "error",
            script_label,
            f"Scheduled script failed: {error_msg}",
        )
        logger.error(
            "scheduled_script_failed",
            schedule=schedule_name,
            script_path=script_path,
            error=error_msg,
            exc_info=True,
        )
        _try_finish_record(
            project_root,
            schedule_name,
            record_id,
            "record_failure",
            error=error_msg,
        )
        _log_execution_event(
            schedule_name=schedule_name,
            job_type="script",
            status="failed",
            duration_seconds=elapsed,
            error=error_msg,
        )
        _broadcast(
            {
                "event": "script_failed",
                "schedule": schedule_name,
                "error": error_msg,
                "timestamp": _ts(),
            }
        )
        _notify(
            sender,
            event_type=EventType.SYNC_FAILED,
            schedule_name=schedule_name,
            error=error_msg,
            duration_seconds=elapsed,
        )
