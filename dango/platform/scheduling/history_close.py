"""dango/platform/scheduling/history_close.py

Close an execution record whose process died, or was stopped, before it closed it.
"""

from __future__ import annotations

from pathlib import Path

from dango.platform.scheduling.history import (
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCESS,
    _connect,
    _finish_record,
)


def record_failure_if_running(db_path: Path, record_id: int, error: str) -> bool:
    """Mark an execution as failed only when it is still ``running``.

    For a process that found another process dead: a row that process closed itself keeps its
    own status and text. Returns True when the row was changed.
    """
    return _fail_when(db_path, record_id, error, {STATUS_RUNNING})


def record_failure_unless_succeeded(db_path: Path, record_id: int, error: str) -> bool:
    """Mark an execution as failed with *error* unless it already ended in success.

    For a sync stopped at its limit: its own "stopped by a signal" failure is replaced by the
    reason (the limit), but a sync that finished just as it was stopped keeps its success.
    Returns True when the row was changed.
    """
    return _fail_when(db_path, record_id, error, None, keep={STATUS_SUCCESS})


def _fail_when(
    db_path: Path,
    record_id: int,
    error: str,
    only: set[str] | None,
    keep: frozenset[str] | set[str] = frozenset(),
) -> bool:
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM execution_history WHERE id = ?", (record_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None or row["status"] in keep or (only is not None and row["status"] not in only):
        return False
    _finish_record(db_path, record_id, STATUS_FAILED, error=error)
    return True
