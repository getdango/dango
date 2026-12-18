"""dango/platform/scheduling/sync_trigger.py

Server-side manual sync runner invoked via SSH from ``dango remote sync``,
and subprocess entrypoint for process-isolated syncs from the web UI and
scheduler.

Usage (on the remote server)::

    /srv/dango/venv/bin/python -m dango.platform.scheduling.sync_trigger \
        '{"sources":["x"],"full_refresh":false}'

Usage (subprocess from web UI / scheduler)::

    python -m dango.platform.scheduling.sync_trigger \
        '{"sources":["x"],"full_refresh":false,"write_progress":true,"source_label":"ui"}'

As a subprocess, everything it writes to stdout and stderr (the sync log file) has secrets
masked as it is written (``dango.utils.log_redaction``).

Prints a JSON result line to stdout on completion::

    {"record_id": 1, "status": "success", "duration_seconds": 42.1}
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dango.logging import get_logger
from dango.platform.scheduling.history import (
    get_scheduler_db_path,
    record_completion,
    record_failure,
    record_start,
)

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Progress file helpers
# ---------------------------------------------------------------------------


def _write_status(state_dir: Path, sync_id: str | None = None, **fields: Any) -> None:
    """Atomically write sync status to state_dir/sync_status_{sync_id}.json.

    Uses write-to-temp + fsync + os.replace() for crash-safe atomic updates.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    filename = f"sync_status_{sync_id}.json" if sync_id else "sync_status.json"
    status_path = state_dir / filename

    data = {
        "pid": os.getpid(),
        "updated_at": datetime.now(tz=timezone.utc).isoformat(),
        **fields,
    }

    # Write to temp file in same directory, then atomic rename
    tmp_f = tempfile.NamedTemporaryFile(
        mode="w",
        dir=state_dir,
        prefix=".sync_status_",
        suffix=".tmp",
        delete=False,
        encoding="utf-8",
        newline="\n",
    )
    try:
        json.dump(data, tmp_f)
        tmp_f.flush()
        os.fsync(tmp_f.fileno())
        tmp_f.close()
        os.replace(tmp_f.name, status_path)
    except Exception:
        # Clean up temp file on failure
        tmp_f.close()
        try:
            os.unlink(tmp_f.name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_failed_sync_history(project_root: Path, sources: list[str], error_msg: str) -> None:
    """Write a failed sync history entry for each source."""
    from dango.utils.sync_history import save_sync_history_entry

    for name in sources:
        save_sync_history_entry(
            project_root,
            name,
            {
                "timestamp": datetime.now(tz=timezone.utc).isoformat(),
                "status": "failed",
                "duration_seconds": 0,
                "rows_processed": 0,
                "error_message": error_msg,
            },
        )


# ---------------------------------------------------------------------------
# Main sync function
# ---------------------------------------------------------------------------


def run_manual_sync(
    project_root: Path,
    sources: list[str],
    full_refresh: bool = False,
    backfill_days: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    write_progress: bool = False,
    source_label: str = "manual",
    skip_dbt: bool = False,
    max_lock_wait: int = 0,
    sync_id: str | None = None,
    record_id: int | None = None,
    allow_empty_replace: bool | None = None,
    record_execution: bool = True,
) -> dict[str, Any]:
    """Execute a manual sync with execution history tracking.

    Args:
        project_root: Dango project root directory.
        sources: List of source names to sync.
        full_refresh: Whether to do a full refresh sync.
        backfill_days: Number of days to backfill, or ``None``.
        start_date: ISO date string for start_date filter.
        end_date: ISO date string for end_date filter.
        write_progress: If True, write progress to .dango/state/sync_status.json.
        source_label: Label for the sync trigger (e.g., "ui", "scheduler", "manual").
        skip_dbt: If True, skip dbt run after data load.
        max_lock_wait: Max seconds to wait for lock (0 = use default of 300s).
        sync_id: Unique identifier for the status file (avoids concurrent clobber).
        record_id: Existing execution history record ID to reuse (avoids double records).
        record_execution: False when the caller keeps the execution record itself (a
            scheduled job): no row is made, and none is closed here.

    Returns:
        Dict with ``record_id``, ``status``, ``duration_seconds``, and optionally
        ``rows_loaded``.
    """
    from dango.config.helpers import load_config
    from dango.ingestion import run_sync
    from dango.utils.redact import redact_project_text

    state_dir = project_root / ".dango" / "state"
    db_path = get_scheduler_db_path(project_root)
    if record_id is None and record_execution:
        record_id = record_start(db_path, source_label, sources=sources)
    start_time = time.time()

    def _close_record(finish: Any, *args: Any) -> None:
        """Close this run's execution row, when this process keeps one."""
        if record_id is not None:
            finish(db_path, record_id, *args)

    def _progress(phase: str, message: str, **extra: Any) -> None:
        if write_progress:
            _write_status(
                state_dir,
                sync_id=sync_id,
                phase=phase,
                message=message,
                sources=sources,
                source_label=source_label,
                record_id=record_id,
                started_at=datetime.fromtimestamp(start_time, tz=timezone.utc).isoformat(),
                elapsed_seconds=round(time.time() - start_time, 1),
                **extra,
            )

    _progress("starting", "Initializing sync")

    def _stopped(source_name: Any = None) -> dict[str, Any]:
        """Record a sync a signal stopped before it finished (a failed sync with a clear reason).

        The source's own history entry (status "interrupted") is written by the runner; this adds
        none, so a stopped sync has one entry. The status file and the execution record reach a
        terminal state, so a poller does not treat the process as crashed.
        """
        where = f" (source '{source_name}')" if source_name else ""
        msg = f"Sync stopped by a signal before it finished{where}"
        _close_record(record_failure, msg)
        _progress("failed", msg, error=msg)
        return {
            "record_id": record_id,
            "status": "failed",
            "duration_seconds": round(time.time() - start_time, 1),
            "error": msg,
            "interrupted": True,
        }

    # --- OAuth validation (before lock) ---
    try:
        from dango.exceptions import OAuthTokenExpiredError, OAuthTokenRevokedError
        from dango.oauth.validation import validate_before_sync

        config = load_config(project_root)
        for name in sources:
            src = config.sources.get_source(name)
            if src is not None:
                validate_before_sync(src.type.value, project_root)
    except (OAuthTokenExpiredError, OAuthTokenRevokedError) as oauth_err:
        error_msg = redact_project_text(
            project_root, f"OAuth validation failed: {oauth_err.user_message}"
        )
        _write_failed_sync_history(project_root, sources, error_msg)
        _close_record(record_failure, error_msg)
        duration = round(time.time() - start_time, 1)
        _progress("failed", error_msg, error=error_msg)
        return {
            "record_id": record_id,
            "status": "failed",
            "duration_seconds": duration,
            "error": error_msg,
        }
    except Exception as e:
        # Non-OAuth errors during validation: continue (benefit of the doubt)
        logger.warning("pre_sync_validation_error", error=str(e), exc_info=True)

    try:
        # Reload config (may have been loaded above for OAuth, but safe to reload)
        config = load_config(project_root)
        resolved = []
        for name in sources:
            src = config.sources.get_source(name)
            if src is not None:
                resolved.append(src)

        if not resolved:
            msg = redact_project_text(
                project_root, f"No valid sources found for: {', '.join(sources)}"
            )
            logger.warning("manual_sync_no_sources", source_names=sources)
            _write_failed_sync_history(project_root, sources, msg)
            _close_record(record_failure, msg)
            duration = round(time.time() - start_time, 1)
            _progress("failed", msg, error=msg)
            return {
                "record_id": record_id,
                "status": "failed",
                "duration_seconds": duration,
                "error": msg,
            }

        # Parse date params
        start_date_obj = None
        if backfill_days is not None:
            start_date_obj = datetime.now(tz=timezone.utc) - timedelta(days=backfill_days)
        elif start_date is not None:
            start_date_obj = datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc)

        end_date_obj = None
        if end_date is not None:
            end_date_obj = datetime.fromisoformat(end_date).replace(tzinfo=timezone.utc)

        _progress("data_load", "Loading data from source")

        _dbt_failed = False

        def _sync_progress_cb(phase: str, message: str) -> None:
            nonlocal _dbt_failed
            if phase == "dbt_failed":
                _dbt_failed = True
            _progress(phase, message)

        sync_result = run_sync(
            project_root=project_root,
            sources=resolved,
            full_refresh=full_refresh,
            start_date=start_date_obj,
            end_date=end_date_obj,
            skip_dbt=skip_dbt,
            progress_callback=_sync_progress_cb,
            allow_empty_replace=allow_empty_replace,
            max_lock_wait=max_lock_wait or 300,
        )

        # Extract rows loaded from sync result
        rows_loaded = 0
        if isinstance(sync_result, dict):
            rows_loaded = sum(
                r.get("rows_loaded", 0)
                for r in sync_result.get("results", [])
                if isinstance(r, dict)
            )

        duration = round(time.time() - start_time, 1)

        # Check for failures: dbt failed OR any source failed
        failed_sources = (
            sync_result.get("failed_sources", []) if isinstance(sync_result, dict) else []
        )

        if isinstance(sync_result, dict) and sync_result.get("interrupted"):
            return _stopped(sync_result.get("interrupted_source"))

        if _dbt_failed:
            error_msg = "dbt models failed"
            _close_record(record_failure, error_msg)
            _progress("failed", error_msg, rows_loaded=rows_loaded, dbt_error=True)
            return {
                "record_id": record_id,
                "status": "failed",
                "duration_seconds": duration,
                "error": error_msg,
                "rows_loaded": rows_loaded,
            }

        if failed_sources:
            error_msg = redact_project_text(
                project_root, "; ".join(f["error"] for f in failed_sources if isinstance(f, dict))
            )
            _close_record(record_failure, error_msg)
            # Only meaningful when exactly one source is in this batch — jobs.py's scheduled-sync
            # loop is the only caller that relies on this key, and it always calls with a single
            # source. Do not extend this to multi-source batches without a real per-source schema
            # change.
            error_type: str | None = None
            if len(failed_sources) == 1 and isinstance(failed_sources[0], dict):
                error_type = failed_sources[0].get("error_type")
            # jobs.py's scheduled-sync loop runs this in a subprocess and only ever sees the
            # sync_status_{sync_id}.json file written by _progress()/_write_status() below — it
            # never sees this function's Python return value. error_type MUST be passed to
            # _progress() (not only set on the return dict) or it never crosses the process
            # boundary and stale-marking exclusion silently becomes a no-op.
            progress_extra: dict[str, Any] = {"error": error_msg}
            if error_type is not None:
                progress_extra["error_type"] = error_type
            _progress("failed", f"Sync failed: {error_msg}", **progress_extra)
            result: dict[str, Any] = {
                "record_id": record_id,
                "status": "failed",
                "duration_seconds": duration,
                "error": error_msg,
                "rows_loaded": rows_loaded,
            }
            if error_type is not None:
                result["error_type"] = error_type
            return result

        _close_record(record_completion)
        # Always write phase="completed" so poll_sync_status_blocking recognises
        # the terminal state.  The return dict carries the semantic status.
        msg = "Data loaded (dbt deferred)" if skip_dbt else "Sync completed successfully"
        _progress("completed", msg, rows_loaded=rows_loaded)
        return {
            "record_id": record_id,
            "status": "data_loaded" if skip_dbt else "success",
            "duration_seconds": duration,
            "rows_loaded": rows_loaded,
        }
    except KeyboardInterrupt:
        # A signal that reached this process outside a source's own handling (dbt, hooks, setup)
        return _stopped()
    except Exception as exc:
        logger.warning("manual_sync_failed", error=str(exc), exc_info=True)
        error_msg = redact_project_text(project_root, str(exc))
        _close_record(record_failure, error_msg)
        _write_failed_sync_history(project_root, sources, error_msg)

        duration = round(time.time() - start_time, 1)
        _progress("failed", f"Sync failed: {error_msg}", error=error_msg)
        return {
            "record_id": record_id,
            "status": "failed",
            "duration_seconds": duration,
            "error": error_msg,
        }


if __name__ == "__main__":
    from dango.ingestion.interrupts import sigterm_as_interrupt
    from dango.logging import configure_logging
    from dango.utils.log_redaction import redact_standard_streams
    from dango.utils.stdio import ensure_safe_stdio

    # Before any output: over SSH, or run by hand, nothing has set the stream encoding.
    ensure_safe_stdio()

    if len(sys.argv) < 2:
        print(
            "Usage: python -m dango.platform.scheduling.sync_trigger '<json>'",
            file=sys.stderr,
        )
        sys.exit(1)

    args: dict[str, Any] = json.loads(sys.argv[1])
    project_root = Path(args.get("project_root", "/srv/dango/project"))
    # Our stdout and stderr are the sync log file (or the SSH caller): mask secrets as written.
    # Before configure_logging, so that its console handler writes through the masking stream.
    out, err = redact_standard_streams(project_root)
    configure_logging()
    # A stop signal (scheduler timeout, ``dango stop``, a service restart) unwinds like Ctrl+C,
    # so the lock, Metabase and pipeline state are dealt with before the process ends.
    with sigterm_as_interrupt():
        result = run_manual_sync(
            project_root=project_root,
            sources=args["sources"],
            full_refresh=args.get("full_refresh", False),
            backfill_days=args.get("backfill_days"),
            start_date=args.get("start_date"),
            end_date=args.get("end_date"),
            write_progress=args.get("write_progress", False),
            source_label=args.get("source_label", "manual"),
            skip_dbt=args.get("skip_dbt", False),
            max_lock_wait=args.get("max_lock_wait", 0),
            sync_id=args.get("sync_id"),
            record_id=args.get("record_id"),
            allow_empty_replace=args.get("allow_empty_replace", None),
            record_execution=args.get("record_execution", True),
        )
    out.finish()
    err.finish()
    # The result line goes to the stream as it was: its error text is already redacted, and a
    # secret value that happens to occur in a field name must not break the caller's JSON.
    print(json.dumps(result), file=sys.__stdout__)
