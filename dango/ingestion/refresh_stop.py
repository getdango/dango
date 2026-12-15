"""dango/ingestion/refresh_stop.py

The stop on plain syncs a staged ``--full-refresh`` holds over its swap (V4-1).

After the swap commits, the live tables are the refreshed ones while the real pipeline's saved
position is still the old one until the runner saves the new one. A hard kill in between (SIGKILL,
an OOM kill, Windows' TerminateProcess at a timeout) used to leave no trace, and the next plain sync
read the refreshed rows again (append tables stored them twice). So the aborted-load stop
(``aborted_load.MARKER``, key ``FULL_REFRESH``) is written just before the swap's transaction
starts and removed once the position is saved (`aborted_load.clear_marker()`): every plain sync is
refused in between, with a text that says what happened and that the full refresh run again repairs
it. A swap that did not commit puts the marker back as it was (`lift_refresh_stop()`).

Writes are atomic (``utils/atomic_files``: a temp file, fsync, ``os.replace``), so a kill during
one leaves the old marker or the new one, never half of one (a stray ``*.tmp`` beside it is
harmless). Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dango.ingestion.aborted_load import FULL_REFRESH, clear_marker, read_marker, write_content
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["RefreshStopNotSaved", "lift_refresh_stop", "stop_for_refresh"]


class RefreshStopNotSaved(RuntimeError):
    """`stop_for_refresh()` could not write the stop: the staged refresh does not swap."""


def stop_for_refresh(pipeline_dir: Path) -> dict[str, Any] | None:
    """Stop plain syncs while a staged full refresh swaps its tables in (V4-1).

    Written just before the swap's transaction starts and removed once the real pipeline's position
    matches the swapped-in tables (`clear_marker()`), so a hard kill anywhere in between leaves the
    stop: after the swap committed, a plain sync from the old position would read the rows the
    refresh loaded again. A record already there (an aborted load, B05) is kept in it; one that
    cannot be read already stops plain syncs and is left as it is. Returns that record (None: there
    was none; ``{}``: unreadable), for `lift_refresh_stop()`. Raises ``OSError``.
    """
    previous = read_marker(pipeline_dir)
    if previous != {}:
        write_content(pipeline_dir, {**(previous or {}), FULL_REFRESH: True})
    return previous


def lift_refresh_stop(pipeline_dir: Path, previous: dict[str, Any] | None) -> bool:
    """Put back what `stop_for_refresh()` replaced: the swap did not commit. False: it could not."""
    try:
        if previous is None:
            return clear_marker(pipeline_dir)
        if previous:
            write_content(pipeline_dir, previous)
    except OSError as exc:
        logger.warning("refresh_stop_not_lifted: %s", type(exc).__name__)
        return False
    return True
