"""dango/platform/scheduling/history_close.py

Close an execution record whose process died before it did.
"""

from __future__ import annotations

from pathlib import Path

from dango.platform.scheduling.history import (
    STATUS_FAILED,
    STATUS_RUNNING,
    _connect,
    _finish_record,
)


def record_failure_if_running(db_path: Path, record_id: int, error: str) -> bool:
    """Mark an execution as failed only when it is still ``running``.

    For a process that found another process dead: a row that process closed itself keeps its
    own status and text. Returns True when the row was changed.
    """
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM execution_history WHERE id = ?", (record_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None or row["status"] != STATUS_RUNNING:
        return False
    _finish_record(db_path, record_id, STATUS_FAILED, error=error)
    return True
