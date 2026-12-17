"""tests/factories/failure_injection.py

Finds every write a sync, full refresh or restore makes, and stops the run at one of them.

A run is first made once in "record" mode: every warehouse statement that changes something (through
any DuckDB connection, Dango's own or dlt's), every file operation Dango code makes (state backup and
restore, renames, deletes) and every dlt pipeline step Dango calls becomes a ``Point`` with a stable
key (the Dango function it came from, plus what it does). Then the run is repeated on a fresh copy for
each point and each failure: an exception, an interrupt (Ctrl+C arrives on the main thread) or a hard
kill (``hard_kill``: no ``finally``, no ``except``, as with SIGKILL). The failure happens just before
the point runs. In "persistent" mode the exception comes back at every later occurrence of that key,
so a retry cannot get past it. In "terminal" mode a warehouse statement fails with an error DuckDB
raises for a row a table refuses (a constraint): dlt fails that load job for good and aborts its
package, after other jobs of the package may have committed (B05).
"""

from __future__ import annotations

import _thread
import contextlib
import errno
import gc
import os
import re
import shutil
import sys
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import patch

import duckdb

# The kill-point choices live beside this module; the suites import them from here
from tests.factories.failure_kill_points import (  # noqa: F401
    kill_points,
    kill_points_first_and_last,
)

EXCEPTION, INTERRUPT, KILL = "exception", "interrupt", "kill"
#: The exception again at every later occurrence of the same key: an error that does not go away on
#: a retry (a full disk, a read-only file, a row the table refuses), not a one-time glitch.
PERSISTENT = "persistent"
#: A warehouse statement fails as a refused row does (``duckdb.ConstraintException``): inside a dlt
#: load job, dlt fails the job terminally and aborts the package. Other points fail as EXCEPTION.
TERMINAL = "terminal"
MODES = (EXCEPTION, INTERRUPT)
KILL_EXIT_CODE = 137

_WRITE_WORDS = (
    "CREATE",
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "COPY",
    "MERGE",
    "TRUNCATE",
    "CHECKPOINT",
)
_TXN_WORDS = ("BEGIN", "COMMIT", "END")
_SKIP_WORDS = ("ROLLBACK", "ABORT")  # failure handling itself: not a point
_THIS = __name__
_HERE = os.path.dirname(os.path.abspath(__file__))


class InjectedFailure(OSError):
    """The injected exception: an I/O error, as a full disk or a failing drive would raise."""

    def __init__(self, where: str) -> None:
        super().__init__(errno.EIO, f"injected failure at {where}")


class InjectedDuckDBFailure(duckdb.IOException):
    """The injected exception for a warehouse statement (what DuckDB raises for an I/O error)."""


class InjectedTerminalFailure(duckdb.ConstraintException):
    """The injected exception in "terminal" mode (what DuckDB raises for a row a table refuses)."""


@dataclass(frozen=True)
class Point:
    key: str  # where it comes from and what it does: stable across runs
    occurrence: int  # 1 for the first time this key is seen in a run
    kind: str  # "sql", "file" or "step"
    in_transaction: bool  # inside an explicit BEGIN ... COMMIT on its connection
    detail: str  # short description (statement head, file name)

    @property
    def site(self) -> str:
        return self.key.split("|", 1)[0]

    def label(self) -> str:
        return f"{self.key}#{self.occurrence}"


@dataclass
class Injector:
    """Records points, or fails at ``target`` (key, occurrence) with ``mode``."""

    mode: str = "record"
    target: tuple[str, int] | None = None
    points: list[Point] = field(default_factory=list)
    fired: Point | None = None
    _seen: Counter = field(default_factory=Counter)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def reach(self, key: str, kind: str, in_transaction: bool, detail: str, error: type) -> None:
        """Called just before a point runs: record it, and fail here if it is the target."""
        with self._lock:
            self._seen[key] += 1
            point = Point(key, self._seen[key], kind, in_transaction, detail)
            self.points.append(point)
            if self.fired is None and self.target == (key, point.occurrence):
                self.fired = point
            elif not (self.mode == PERSISTENT and self.fired and self.fired.key == key):
                return
        if self.mode == KILL:
            hard_kill()
        if self.mode == INTERRUPT:
            if threading.current_thread() is threading.main_thread():
                raise KeyboardInterrupt(f"injected interrupt at {point.label()}")
            # Ctrl+C reaches the main thread; the worker's statement goes on
            _thread.interrupt_main()
            return
        if self.mode == TERMINAL and kind == "sql":
            raise InjectedTerminalFailure(point.label())
        raise error(point.label())


def hard_kill(code: int = KILL_EXIT_CODE) -> NoReturn:
    """End this process at once, as SIGKILL (or Task Manager's End task) would.

    No ``finally``, ``except`` or atexit handler runs, and no library's own shutdown code either.
    On POSIX ``os._exit`` is such a kill. On Windows it is not: it calls ExitProcess, which stops
    the other threads (a dlt load worker, a DuckDB thread) wherever they are and then runs the
    shutdown code of every loaded library against that half-stopped state. Now and then DuckDB's
    shutdown code frees an object that a stopped thread left half-built, fails with an access
    violation, and the process ends with 0xC0000005 instead of *code*, after the point was reached.
    TerminateProcess, what a real kill on Windows does, runs none of that code.
    """
    sys.stdout.flush()
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), code)
    os._exit(code)  # POSIX; on Windows only if TerminateProcess failed


_ACTIVE: list[Injector] = []


def _site() -> str:
    """The Dango function this call came from (the nearest frame in the dango package)."""
    frame = sys._getframe(2)
    first_outside: str | None = None
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module != _THIS and first_outside is None:
            first_outside = module
        if module.startswith("dango."):
            via = "" if first_outside and first_outside.startswith("dango.") else "via-dlt:"
            return f"{via}{module}.{frame.f_code.co_name}"
        frame = frame.f_back
    return f"dlt-worker:{first_outside}"


def _called_from_dango() -> bool:
    """True when the immediate caller (outside this module) is Dango code."""
    frame = sys._getframe(2)
    while frame is not None and frame.f_globals.get("__name__") == _THIS:
        frame = frame.f_back
    return frame is not None and frame.f_globals.get("__name__", "").startswith("dango.")


#: Joins the statement heads of a batch in its key (see ``_shape``).
BATCH_JOIN = " + "

_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")


def _statement_words(sql: str) -> list[str]:
    """The leading keywords of every statement in *sql* (a batch may hold several)."""
    text = _COMMENT.sub(" ", sql)
    words = []
    for part in text.split(";"):
        tokens = part.split()
        if tokens:
            words.append(" ".join(tokens[:2]).upper())
    return words


def _shape(sql: str) -> str:
    """The statement with names and values taken out, so the same site gives the same key.

    A batch of several statements is keyed by the sorted set of its statement heads: dlt sends its
    CREATE TABLE statements as one batch, and their order can change from run to run.
    """
    text = _QUOTED.sub("?", _COMMENT.sub(" ", sql))
    text = re.sub(r"\d+", "?", text)
    heads = {" ".join(part.split()[:3]).upper() for part in text.split(";") if part.split()}
    head = BATCH_JOIN.join(sorted(heads))
    if "_DLT_" in sql.upper() and "dlt" not in head:
        head += " <dlt-table>"
    if "_staging" in sql:
        head += " <staging>"
    if "_pre_refresh_backup" in sql:
        head += " <backup>"
    if "_dango_file_metadata" in sql:
        head += " <file-metadata>"
    return head


class _Conn:
    """A DuckDB connection that reports its writes to the active injector."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._in_txn = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __enter__(self) -> _Conn:
        self._inner.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._inner.__exit__(*exc)

    def _before(self, sql: Any) -> None:
        if not isinstance(sql, str) or not _ACTIVE:
            return
        words = _statement_words(sql)
        firsts = [w.split()[0] for w in words]
        if any(w in _SKIP_WORDS for w in firsts):
            self._in_txn = False
            return
        if not any(w in _WRITE_WORDS or w in _TXN_WORDS for w in firsts):
            return
        key = f"{_site()}|sql:{_shape(sql)}"
        in_txn = self._in_txn and firsts[0] not in ("COMMIT", "END")
        _ACTIVE[-1].reach(key, "sql", in_txn, " ".join(sql.split())[:90], InjectedDuckDBFailure)

    def _after(self, sql: Any) -> None:
        if not isinstance(sql, str):
            return
        for word in _statement_words(sql):
            first = word.split()[0]
            if first == "BEGIN":
                self._in_txn = True
            elif first in ("COMMIT", "END", "ROLLBACK", "ABORT"):
                self._in_txn = False

    def execute(self, sql: Any, *args: Any, **kwargs: Any) -> Any:
        self._before(sql)
        result = self._inner.execute(sql, *args, **kwargs)
        self._after(sql)
        return self if result is self._inner else result

    def executemany(self, sql: Any, *args: Any, **kwargs: Any) -> Any:
        self._before(sql)
        result = self._inner.executemany(sql, *args, **kwargs)
        self._after(sql)
        return self if result is self._inner else result

    def sql(self, sql: Any, *args: Any, **kwargs: Any) -> Any:
        self._before(sql)
        result = self._inner.sql(sql, *args, **kwargs)
        self._after(sql)
        return result

    def begin(self) -> Any:
        self._before("BEGIN TRANSACTION")
        result = self._inner.begin()
        self._in_txn = True
        return result

    def commit(self) -> Any:
        self._before("COMMIT")
        result = self._inner.commit()
        self._in_txn = False
        return result

    def rollback(self) -> Any:
        self._in_txn = False
        return self._inner.rollback()

    def cursor(self) -> _Conn:
        return _Conn(self._inner.cursor())

    def duplicate(self) -> _Conn:
        return _Conn(self._inner.duplicate())


_FILE_OPS: list[tuple[Any, str]] = [
    (shutil, "rmtree"),
    (shutil, "copytree"),
    (shutil, "copy2"),
    (shutil, "move"),
    (shutil, "copyfileobj"),
    (os, "replace"),
    (os, "rename"),
    (os, "remove"),
    (os, "unlink"),
    (Path, "unlink"),
    (Path, "rename"),
    (Path, "replace"),
]

_DLT_STEPS = ("extract", "normalize", "load", "drop", "drop_pending_packages")


def _file_op(owner: Any, name: str, real: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        if _ACTIVE and _called_from_dango():
            target = args[0] if args else ""
            detail = f"{name} {Path(str(target)).name}"
            _ACTIVE[-1].reach(f"{_site()}|file:{name}", "file", False, detail, InjectedFailure)
        return real(*args, **kwargs)

    return wrapper


def _dlt_step(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        from_dango = _ACTIVE and _called_from_dango()
        if from_dango:
            _ACTIVE[-1].reach(f"{_site()}|step:{name}", "step", False, name, InjectedFailure)
        result = real(self, *args, **kwargs)
        if from_dango and _ACTIVE:
            key = f"{_site()}|step:{name}:returned"
            _ACTIVE[-1].reach(key, "step", False, f"{name} returned", InjectedFailure)
        return result

    return wrapper


def _state_save(real: Callable[..., Any]) -> Callable[..., Any]:
    """dlt's save of a pipeline's ``state.json`` (the saved position), as a file point.

    dlt saves it from inside its own code (an extract step, ``managed_state()``), so the caller is
    never Dango's: the point is keyed by the Dango function that set it off (V4-5: the save after a
    staged refresh's swap was no point, and a kill just before it was never tried).
    """

    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _ACTIVE:
            key = f"{_site()}|file:state.json"
            _ACTIVE[-1].reach(key, "file", False, "save state.json", InjectedFailure)
        return real(self, *args, **kwargs)

    return wrapper


@contextlib.contextmanager
def injecting(injector: Injector) -> Iterator[Injector]:
    """Watch every warehouse connection, Dango file operation, dlt step and dlt state save while
    active."""
    from dlt.pipeline.pipeline import Pipeline

    real_connect = duckdb.connect

    def connect(*args: Any, **kwargs: Any) -> Any:
        return _Conn(real_connect(*args, **kwargs))

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(duckdb, "connect", connect))
        for owner, name in _FILE_OPS:
            real = getattr(owner, name)
            stack.enter_context(patch.object(owner, name, _file_op(owner, name, real)))
        for name in _DLT_STEPS:
            real = getattr(Pipeline, name)
            stack.enter_context(patch.object(Pipeline, name, _dlt_step(name, real)))
        save = Pipeline._save_state
        stack.enter_context(patch.object(Pipeline, "_save_state", _state_save(save)))
        _ACTIVE.append(injector)
        try:
            yield injector
        finally:
            _ACTIVE.remove(injector)


def run_injected(injector: Injector, run: Callable[[], Any]) -> tuple[Any, str | None]:
    """Run *run* under *injector*; return its result, or the name of the exception it raised.

    The exception itself is not kept: its traceback holds the frames, and with them any warehouse
    connection the failed code left open, which the next step could then not open again. In a real
    run the traceback goes away once the error is reported.
    """
    threads_before = set(threading.enumerate())
    result, error = _run(injector, run)
    name = None
    if error is not None:
        name = type(error).__name__
        traceback.clear_frames(error.__traceback__)
        del error
    settle(threads_before)
    return result, name


def settle(threads_before: set[threading.Thread], timeout: float = 60.0) -> None:
    """Wait for worker threads the run started (an interrupted dlt load leaves them finishing their
    statement) and let go of the connections they held, so the next step sees the files on disk."""
    deadline = time.monotonic() + timeout
    for thread in set(threading.enumerate()) - threads_before:
        thread.join(max(0.0, deadline - time.monotonic()))
    gc.collect()


def _run(injector: Injector, run: Callable[[], Any]) -> tuple[Any, BaseException | None]:
    with injecting(injector):
        try:
            try:
                return run(), None
            finally:
                # A Ctrl+C sent from a dlt worker thread lands on the next main-thread bytecode
                for _ in range(1000):
                    pass
        except BaseException as exc:  # an interrupt or the injected failure: the outcome to check
            return None, exc


def load_job_statements(points: list[Point]) -> list[Point]:
    """The statements dlt's load jobs run in its worker threads, each batch and first statement.

    A terminal failure there fails that job for good, and dlt aborts the package (TERMINAL).
    """
    return [p for p in first_and_batch_occurrences(points) if p.site.startswith("dlt-worker:")]


def first_occurrences(points: list[Point]) -> list[Point]:
    """One point per key (its first occurrence), in run order."""
    seen: set[str] = set()
    out = []
    for point in points:
        if point.key not in seen:
            seen.add(point.key)
            out.append(point)
    return out


def first_and_batch_occurrences(points: list[Point]) -> list[Point]:
    """One point per key (its first occurrence), plus every later occurrence of a batch's key.

    A batch of statements is keyed by the kinds of statement it holds (see ``_shape``), so two
    different batches of the same kinds share a key. Each of them stays a point of its own.
    """
    seen: set[str] = set()
    out = []
    for point in points:
        is_batch = point.kind == "sql" and BATCH_JOIN in point.key.split("|sql:", 1)[-1]
        if point.key not in seen or is_batch:
            seen.add(point.key)
            out.append(point)
    return out


def edge_occurrences(points: list[Point]) -> list[Point]:
    """The first and the last occurrence of each key, in run order.

    The first is the state before that code ran at all; the last, for code that runs once per file
    or table, the state with all but one of them done.
    """
    last = {point.key: point for point in points}
    return [p for p in points if p.occurrence == 1 or last[p.key] is p]


def sites(points: list[Point]) -> set[str]:
    return {point.site for point in points}


def copy_project(src: Path, dst: Path) -> Path:
    """A fresh copy of a prepared project (warehouse, files, dlt state) for one case."""
    shutil.copytree(src, dst, symlinks=True)
    return dst


def here() -> str:
    return _HERE
