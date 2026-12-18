"""tests/factories/swap_sigint_child.py

Child process for the V4-1 commit-interrupt test: one staged ``--full-refresh`` of the ``ev`` events
source (ids 1..5, append, incremental) that receives a real SIGINT a few milliseconds into its swap's
``COMMIT``. DuckDB may then commit and still raise ``RuntimeError("Query interrupted")``. The swap
transaction also writes a large table outside the source's schema, so its ``COMMIT`` takes long
enough for the signal to land inside it.

usage: python -m tests.factories.swap_sigint_child <project> <method> <delay in ms>
It prints the refresh's outcome on its last line and exits 0.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any

import dango.ingestion.dlt_runner as dr
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import sync
from tests.factories.refresh_cursor_runs import events

PAD_ROWS = 2_000_000


class _SignalDuringCommit:
    """The swap's connection: a SIGINT is sent *delay* seconds after COMMIT starts."""

    def __init__(self, con: Any, delay: float) -> None:
        self._con = con
        self._delay = delay

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        if sql == "COMMIT":
            self._con.execute(f"CREATE TABLE main.pad AS SELECT range AS n FROM range({PAD_ROWS})")
            timer = threading.Timer(self._delay, os.kill, (os.getpid(), signal.SIGINT))
            timer.start()
        return self._con.execute(sql, *args, **kwargs)


def main(argv: list[str]) -> int:
    project, method, delay = Path(argv[0]), argv[1], float(argv[2]) / 1000
    real = dr._connect_with_lock_retry

    def connect(path: Any, source: str, op: str, **kw: Any) -> Any:
        con = real(path, source, op, **kw)
        return _SignalDuringCommit(con, delay) if op == "fullrefresh-staging-swap" else con

    dr._connect_with_lock_retry = connect  # type: ignore[assignment]
    # A parent that ignores SIGINT passes that on: the signal would never reach the swap
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        result = sync(DltPipelineRunner(project), method, "ev", events(5), full_refresh=True)
        outcome = f"{result.get('status')}: {result.get('error', '')}"
    except KeyboardInterrupt:
        outcome = "interrupted"
    print(f"\n{' '.join(outcome.split())}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
