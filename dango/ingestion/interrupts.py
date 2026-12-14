"""dango/ingestion/interrupts.py

Turn an interrupt that dlt or DuckDB wrapped back into a ``KeyboardInterrupt``.

When Ctrl+C lands inside a dlt pipeline step (extract, normalize, load), dlt raises
``PipelineStepFailed`` with the ``KeyboardInterrupt`` inside it. Left alone, the runner would retry
the step or report the sync as failed. DuckDB does the same for a query: a signal that arrives
during a query comes back as ``duckdb.InterruptException`` or as a ``RuntimeError`` whose cause is
the ``KeyboardInterrupt``. Level 1 module (``dlt``, ``duckdb`` and the standard library only).
"""

from __future__ import annotations

import signal
import sys
import threading
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import duckdb
from dlt.pipeline.exceptions import PipelineStepFailed

_MAX_DEPTH = 6


def _error_chain(error: BaseException) -> Iterator[BaseException]:
    """*error* and everything it wraps (dlt's ``exception``, ``__cause__``, ``__context__``)."""
    stack: list[tuple[BaseException, int]] = [(error, 0)]
    seen: set[int] = set()
    while stack:
        current, depth = stack.pop()
        if id(current) in seen or depth > _MAX_DEPTH:
            continue
        seen.add(id(current))
        yield current
        inner = getattr(current, "exception", None)
        for candidate in (inner, current.__cause__, current.__context__):
            if isinstance(candidate, BaseException):
                stack.append((candidate, depth + 1))


def wraps_interrupt(error: BaseException) -> bool:
    """True when *error* is, or was raised because of, a ``KeyboardInterrupt``."""
    return any(isinstance(current, KeyboardInterrupt) for current in _error_chain(error))


@contextmanager
def interrupts_stay_interrupts() -> Iterator[None]:
    """Re-raise a dlt-wrapped interrupt as ``KeyboardInterrupt``; other errors pass unchanged."""
    try:
        yield
    except PipelineStepFailed as exc:
        if wraps_interrupt(exc):
            raise KeyboardInterrupt from exc
        raise


def is_interrupt(error: BaseException) -> bool:
    """True when *error* is DuckDB's or dlt's report of an interrupt (Ctrl+C, SIGTERM)."""
    return isinstance(error, duckdb.InterruptException) or wraps_interrupt(error)


def reraise_if_interrupt(error: BaseException) -> None:
    """Raise ``KeyboardInterrupt`` (from *error*) when *error* reports an interrupt.

    Call it first in an ``except Exception`` that wraps DuckDB work, so a Ctrl+C is not counted
    as a failed file or a schema mismatch.
    """
    if is_interrupt(error):
        raise KeyboardInterrupt from error


def reraise_current_if_interrupt() -> None:
    """:func:`reraise_if_interrupt` for the exception being handled (call inside ``except``)."""
    error = sys.exc_info()[1]
    if error is not None:
        reraise_if_interrupt(error)


# Warehouse write connections opened on the main thread (`_connect_with_lock_retry`). A Ctrl+C
# reaches Python while DuckDB runs a statement, but DuckDB's own worker threads go on with it:
# the next statement on that connection (a ROLLBACK, a DROP of a temp table, close()) then waits
# until they have finished the whole interrupted statement (seen on Windows and macOS), and no Python signal
# handler runs meanwhile, so a second Ctrl+C does not help. Telling DuckDB to stop first ends it.
_stoppable: weakref.WeakSet[duckdb.DuckDBPyConnection] = weakref.WeakSet()


def stop_with_interrupts(conn: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    """Have an interrupt under :func:`sigterm_as_interrupt` also stop *conn*'s statement.

    Only a connection opened on the main thread is kept (signal handlers run there); the set holds
    it weakly, so a closed or dropped connection needs no unregistering. Returns *conn*.
    """
    if threading.current_thread() is threading.main_thread():
        _stoppable.add(conn)
    return conn


def _stop_running_statements() -> None:
    for conn in list(_stoppable):
        try:
            conn.interrupt()  # sets DuckDB's flag; also fine when nothing runs or it is closed
        except Exception:
            pass


def _raise_keyboard_interrupt(signum: int, frame: object) -> None:
    _stop_running_statements()
    raise KeyboardInterrupt


@contextmanager
def sigterm_as_interrupt() -> Iterator[None]:
    """Make SIGTERM raise ``KeyboardInterrupt`` while the block runs, like Ctrl+C does.

    Without it a SIGTERM (stop, cancel, shutdown) ends the process on the spot and no cleanup
    runs. Both SIGTERM and Ctrl+C (SIGINT) then also stop the DuckDB statement running on a
    connection given to :func:`stop_with_interrupts`, before ``KeyboardInterrupt`` is raised.
    Only the default dispositions are replaced (SIGTERM's ``SIG_DFL``, SIGINT's
    ``default_int_handler``): a handler somebody else installed stays, and off the main thread
    (where ``signal.signal`` is not allowed) nothing changes. On Windows a SIGTERM sent to a
    process ends it without running a handler; Ctrl+C there runs the SIGINT handler.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    replaced: dict[int, Any] = {}
    if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
        replaced[signal.SIGTERM] = signal.SIG_DFL
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        replaced[signal.SIGINT] = signal.default_int_handler
    for signum in replaced:
        signal.signal(signum, _raise_keyboard_interrupt)
    try:
        yield
    finally:
        for signum, previous in replaced.items():
            signal.signal(signum, previous)
