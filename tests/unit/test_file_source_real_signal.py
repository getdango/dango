"""tests/unit/test_file_source_real_signal.py

WP-64: a real SIGINT / SIGTERM sent to a child process in the middle of a file load (real DuckDB).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import duckdb
import pytest

import dango
from dango.config.models import (
    CSVSourceConfig,
    DataSource,
    LocalFilesSourceConfig,
    SourceType,
)
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.console_interrupt import ACCEPT_CTRL_C, OWN_CONSOLE, press_ctrl_c

NAME = "orders"
SCHEMA = f"raw_{NAME}"
_TABLES_SQL = f"SELECT table_name FROM information_schema.tables WHERE table_schema = '{SCHEMA}'"

# The child interrupts nothing itself. A function DuckDB calls from inside the slow query for
# big.csv writes the marker file, so the query is running when the parent sends its one real
# signal. The query runs on DuckDB's default threads, as a person's load does. If the child is
# still running STACKS_AFTER seconds after the marker, faulthandler writes every thread's stack to
# child-stacks.txt (from a C thread, without the GIL), and trace.txt says whether Dango's signal
# handler ran: a test that fails says where the child was.
STACKS_AFTER = 40
CHILD = (
    ACCEPT_CTRL_C
    + """
import faulthandler, json, os, signal, sys, threading, time
from pathlib import Path
from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion import csv_loader, interrupts
from dango.ingestion.dlt_runner import DltPipelineRunner

root, marker, kind, refresh = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4] == "1"
watchdog = threading.Timer(120, lambda: os._exit(97))
watchdog.daemon = True
watchdog.start()
signal.signal(signal.SIGINT, signal.default_int_handler)  # as in a terminal, not inherited
stacks = open(root / "child-stacks.txt", "w", encoding="utf-8")
faulthandler.dump_traceback_later(80, file=stacks)  # re-armed below once the marker is written
trace = open(root / "trace.txt", "a", encoding="utf-8", buffering=1)
product_handler = interrupts._raise_keyboard_interrupt

def traced_handler(signum, frame):  # Dango's own handler, which sigterm_as_interrupt installs
    trace.write("signal %d handler ran at %.3f\\n" % (signum, time.monotonic()))
    product_handler(signum, frame)

interrupts._raise_keyboard_interrupt = traced_handler
"""
    + f"STACKS_AFTER = {STACKS_AFTER}\n"
    + """

original = csv_loader.CSVLoader._build_insert_select

def patched(self, conn, temp_table, target_table):
    name = conn.execute(f"SELECT _dango_filename FROM {temp_table} LIMIT 1").fetchone()[0]
    if name == "big.csv":
        # DuckDB's default threads, as in a person's load: after the interrupt, DuckDB's worker
        # threads must stop too, or the cleanup statement waits for them (seen on Windows and macOS)

        def announce():
            # called by DuckDB once, from inside the running query: the marker means the query runs
            faulthandler.dump_traceback_later(STACKS_AFTER, file=stacks)
            trace.write("marker at %.3f\\n" % time.monotonic())
            marker.write_text("in-load", encoding="utf-8")
            return 1

        conn.create_function("announce", announce, [], "INTEGER", side_effects=True)
        conn.execute(
            "WITH m AS MATERIALIZED (SELECT announce() AS a) SELECT count(*) "
            "FROM range(2000000000) a(x), range(1000) b(y), m WHERE (x * y) % 7 = m.a"
        ).fetchall()
    return original(self, conn, temp_table, target_table)

csv_loader.CSVLoader._build_insert_select = patched
uploads = root / "uploads"
if kind == "csv":
    src = DataSource(name="orders", type=SourceType.CSV,
                     csv=CSVSourceConfig(directory=uploads, file_pattern="*.csv"))
else:
    src = DataSource(name="orders", type=SourceType.LOCAL_FILES,
                     local_files=LocalFilesSourceConfig(directory=uploads, file_pattern="*.csv"))
result = DltPipelineRunner(root).run_source(src, full_refresh=refresh)
print("RESULT:" + json.dumps({"status": result.get("status")}))
"""
)


def _source(kind: str, root: Path) -> DataSource:
    if kind == "csv":
        cfg = CSVSourceConfig(directory=root / "uploads", file_pattern="*.csv")
        return DataSource(name=NAME, type=SourceType.CSV, csv=cfg)
    cfg = LocalFilesSourceConfig(directory=root / "uploads", file_pattern="*.csv")
    return DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=cfg)


def _query(db: Path, sql: str) -> list[tuple]:
    conn = duckdb.connect(str(db), config={"access_mode": "read_only"})
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _run_child_and_signal(root: Path, kind: str, refresh: bool, sig: int) -> tuple[int, str]:
    marker = root / "marker.txt"
    script = root / "child_script.py"
    script.write_text(CHILD, encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(dango.__file__).resolve().parents[1]),
        "DO_NOT_TRACK": "1",
        "DANGO_TELEMETRY": "false",
        "RUNTIME__DLTHUB_TELEMETRY": "false",
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        "PYTHONUTF8": "1",  # the child prints emoji; a Windows pipe would use the ANSI code page
    }
    proc = subprocess.Popen(
        [sys.executable, str(script), str(root), str(marker), kind, "1" if refresh else "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        env=env,
        creationflags=OWN_CONSOLE,
    )
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.extend(proc.stdout or ()), daemon=True)
    reader.start()

    def failure(what: str) -> AssertionError:
        proc.kill()
        proc.wait()
        reader.join(timeout=10)
        notes = [
            f"{what} (parent clock {time.monotonic():.3f}); its output:",
            "".join(lines)[-2000:],
        ]
        for name in ("trace.txt", "child-stacks.txt"):
            path = root / name
            text = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
            notes.append(f"--- {name} ---\n{text[-4000:] or '(empty)'}")
        return AssertionError("\n".join(notes))

    try:
        deadline = time.monotonic() + 90
        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)  # waiting for the child's marker, not ordering anything
        if not marker.exists():
            raise failure("child never reached the load")
        # One signal, sent once the query is running (the marker). Never a second one: a person
        # presses once, and a second Ctrl+C would land in the cleanup this test checks.
        if sig == signal.SIGINT:
            press_ctrl_c(proc)  # Ctrl+C, on Windows too
        else:
            proc.send_signal(sig)
        sent = time.monotonic()
        try:
            proc.wait(timeout=STACKS_AFTER + 20)  # the stacks are written by then
        except subprocess.TimeoutExpired:
            raise failure(f"child did not exit after the signal sent at {sent:.3f}") from None
        reader.join(timeout=10)
        return proc.returncode, "".join(lines)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("kind", ["csv", "local_files"])
@pytest.mark.parametrize(
    ("sig", "refresh"),
    [(signal.SIGINT, True), (signal.SIGTERM, True), (signal.SIGINT, False)],
)
def test_real_signal_in_a_file_load_is_an_interrupt_and_keeps_the_previous_data(
    kind, sig, refresh, tmp_path
):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "a.csv").write_text("id,item\n1,a\n2,b\n", encoding="utf-8")
    (uploads / "b.csv").write_text("id,item\n3,c\n", encoding="utf-8")
    runner = DltPipelineRunner(tmp_path)
    fn = runner._run_csv_source if kind == "csv" else runner._run_local_files_source
    assert fn(_source(kind, tmp_path))["status"] == "success"
    before_rows = _query(runner.duckdb_path, f"SELECT * FROM {SCHEMA}.{NAME} ORDER BY id")
    before_meta = _query(runner.duckdb_path, "SELECT * FROM _dango_file_metadata ORDER BY 2")
    (uploads / "big.csv").write_text("id,item\n4,d\n", encoding="utf-8")

    code, out = _run_child_and_signal(tmp_path, kind, refresh, sig)

    results = [ln for ln in out.splitlines() if ln.startswith("RESULT:")]
    assert code == 0, out[-2000:]
    assert json.loads(results[-1][len("RESULT:") :]) == {"status": "interrupted"}
    tables = {t for (t,) in _query(runner.duckdb_path, _TABLES_SQL)}
    assert tables == {NAME}  # no backup table, no temp table left behind
    assert not _query(
        runner.duckdb_path,
        "SELECT table_name FROM information_schema.tables WHERE table_name LIKE '\\_temp\\_%' ESCAPE '\\'",
    )
    assert _query(runner.duckdb_path, f"SELECT * FROM {SCHEMA}.{NAME} ORDER BY id") == before_rows
    assert _query(runner.duckdb_path, "SELECT * FROM _dango_file_metadata ORDER BY 2") == (
        before_meta
    )
