"""tests/unit/test_interrupt_stops_duckdb.py

The handler sigterm_as_interrupt installs also stops the running DuckDB statement of a warehouse
write connection. Seen on Windows: without it, the cleanup statement after Ctrl+C waits for
DuckDB's worker threads to finish the whole interrupted statement. The real Ctrl+C is in
test_file_source_real_signal.py.
"""

from __future__ import annotations

import signal
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import duckdb
import pytest


class _Conn:
    def __init__(self, fails: bool = False) -> None:
        self.interrupted = 0
        self.fails = fails

    def interrupt(self) -> None:
        self.interrupted += 1
        if self.fails:
            raise duckdb.ConnectionException("Connection already closed!")


def _as_conn(conn: _Conn) -> duckdb.DuckDBPyConnection:
    return cast(duckdb.DuckDBPyConnection, conn)  # a stand-in with interrupt() only


def _sigint_handler() -> Callable[[int, object], object]:
    handler = signal.getsignal(signal.SIGINT)
    assert callable(handler)
    return handler


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_the_handler_stops_the_running_statement_of_a_registered_connection(signum):
    from dango.ingestion.interrupts import sigterm_as_interrupt, stop_with_interrupts

    before = signal.getsignal(signum)
    conn, closed = _Conn(), _Conn(fails=True)
    assert stop_with_interrupts(_as_conn(conn)) is conn
    stop_with_interrupts(_as_conn(closed))
    with sigterm_as_interrupt():
        handler = signal.getsignal(signum)
        assert callable(handler)
        with pytest.raises(KeyboardInterrupt):  # also when a connection is already closed
            handler(signum, None)
    assert (conn.interrupted, closed.interrupted) == (1, 1)
    assert signal.getsignal(signum) == before


def test_a_real_closed_connection_does_not_keep_the_interrupt_from_being_raised():
    from dango.ingestion.interrupts import sigterm_as_interrupt, stop_with_interrupts

    conn = stop_with_interrupts(duckdb.connect())
    conn.close()
    with sigterm_as_interrupt():
        with pytest.raises(KeyboardInterrupt):
            _sigint_handler()(signal.SIGINT, None)


def test_a_connection_opened_off_the_main_thread_is_not_stopped():
    from dango.ingestion.interrupts import sigterm_as_interrupt, stop_with_interrupts

    conn = _Conn()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(stop_with_interrupts, _as_conn(conn)).result(timeout=10)
    with sigterm_as_interrupt():
        with pytest.raises(KeyboardInterrupt):
            _sigint_handler()(signal.SIGINT, None)
    assert conn.interrupted == 0


def test_a_custom_sigint_handler_is_left_alone():
    from dango.ingestion.interrupts import sigterm_as_interrupt

    def custom(signum, frame):  # pragma: no cover - never called
        raise AssertionError("not called")

    previous = signal.signal(signal.SIGINT, custom)
    try:
        with sigterm_as_interrupt():
            assert signal.getsignal(signal.SIGINT) is custom
        assert signal.getsignal(signal.SIGINT) is custom
    finally:
        signal.signal(signal.SIGINT, previous)


def test_the_warehouse_write_connection_is_registered(tmp_path):
    from dango.ingestion import interrupts
    from dango.ingestion.dlt_runner import _connect_with_lock_retry

    conn = _connect_with_lock_retry(tmp_path / "w.duckdb", "orders", "test")
    try:
        assert conn in interrupts._stoppable
    finally:
        conn.close()


def test_the_connection_made_with_metabase_stopped_is_registered(tmp_path, monkeypatch):
    """The last-resort path (Metabase stopped after every retry hit a lock) registers too."""
    from dango.ingestion import dlt_runner, interrupts

    def locked(path: str) -> duckdb.DuckDBPyConnection:
        raise duckdb.IOException('Could not set lock on file "w.duckdb": Conflicting lock is held')

    made: list[duckdb.DuckDBPyConnection] = []
    real_connect = duckdb.connect

    def with_metabase_stopped(path, project_root, source_name, operation):
        made.append(real_connect(str(path)))
        return made[0]

    monkeypatch.setattr(duckdb, "connect", locked)
    monkeypatch.setattr(dlt_runner.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(dlt_runner, "_connect_with_metabase_stopped", with_metabase_stopped)
    monkeypatch.setattr(dlt_runner.console, "print", lambda *args, **kwargs: None)
    conn = dlt_runner._connect_with_lock_retry(
        tmp_path / "w.duckdb", "orders", "test", project_root=tmp_path
    )
    try:
        assert made == [conn]
        assert conn in interrupts._stoppable
    finally:
        conn.close()
