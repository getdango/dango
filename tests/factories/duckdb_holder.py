"""tests/factories/duckdb_holder.py

A second process that holds a DuckDB file open, so tests see DuckDB's real lock error text.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_HOLDER = (
    "import duckdb, os, sys\n"
    "conn = duckdb.connect(sys.argv[1])\n"
    "print(os.getpid(), flush=True)\n"
    "sys.stdin.read()\n"
)


def make_warehouse(path: Path) -> Path:
    """Create a small warehouse (one raw table) at *path* and return it."""
    import duckdb

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(path))
    try:
        conn.execute("CREATE SCHEMA IF NOT EXISTS raw_test_csv")
        conn.execute("CREATE TABLE raw_test_csv.\"test_csv\" AS SELECT 1 AS id, 'a' AS name")
    finally:
        conn.close()
    return path


@contextmanager
def hold_warehouse(path: Path) -> Iterator[int]:
    """Hold *path* open for writing in another process; yield that process's pid."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line.isdigit(), f"holder did not start: {line!r}"
        yield int(line)
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        proc.wait(timeout=20)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()


# Like `dango run` (dbt-duckdb) or another source's load: the dbt lock (optional) and a write
# connection, held until stdin closes; then the connection is closed before the lock is released.
_WRITER = (
    "import duckdb, os, sys\n"
    "from pathlib import Path\n"
    "from dango.utils.dbt_lock import DbtLock\n"
    "lock = DbtLock(Path(sys.argv[2]), source='cli', operation='dbt run') if sys.argv[3] == 'lock' "
    "else None\n"
    "if lock is not None:\n"
    "    lock.acquire(timeout=0)\n"
    "conn = duckdb.connect(sys.argv[1])\n"
    "print(os.getpid(), flush=True)\n"
    "sys.stdin.read()\n"
    "conn.close()\n"
    "if lock is not None:\n"
    "    lock.release()\n"
)


class Writer:
    """The other process; ``release()`` makes it close its connection (then its lock) and exit."""

    def __init__(self, process: subprocess.Popen[str], pid: int) -> None:
        self.process, self.pid = process, pid

    def release(self) -> None:
        if self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
            assert self.process.wait(timeout=20) == 0


@contextmanager
def writing_elsewhere(project_root: Path, *, dbt_lock: bool) -> Iterator[Writer]:
    """Another process writes to the project's warehouse (holding the dbt lock if *dbt_lock*)."""
    import dango

    env = {
        **os.environ,
        "PYTHONPATH": str(Path(dango.__file__).resolve().parents[1]),
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _WRITER,
            str(project_root / "data" / "warehouse.duckdb"),
            str(project_root),
            "lock" if dbt_lock else "nolock",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line.isdigit(), f"writer did not start: {line!r}"
        yield Writer(proc, int(line))
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        try:
            proc.wait(timeout=20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()


def real_lock_error(path: Path, *, read_only: bool = False) -> tuple[Exception, int]:
    """Provoke DuckDB's real lock error on *path* from a second process; return (error, holder pid)."""
    import duckdb

    config = {"access_mode": "read_only"} if read_only else {}
    with hold_warehouse(path) as pid:
        try:
            duckdb.connect(str(path), config=config)
        except duckdb.IOException as exc:
            return exc, pid
    raise AssertionError("expected DuckDB to refuse the second connection")
