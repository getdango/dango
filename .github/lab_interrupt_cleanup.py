""".github/lab_interrupt_cleanup.py

TEMPORARY (M7 lab). Ctrl+C during a long multi-threaded DuckDB query, then the next statement on the connection.

usage: interrupt_cleanup.py THREADS PRODUCT_HANDLER(0/1) ROWS DIR
"""

import os
import signal
import sys
import threading
import time

import duckdb

threads = int(sys.argv[1])
product = sys.argv[2] == "1"
rows = int(sys.argv[3])
con = duckdb.connect(os.path.join(sys.argv[4], "w.duckdb"))
if product:
    from dango.ingestion.interrupts import sigterm_as_interrupt, stop_with_interrupts

    stop_with_interrupts(con)
    handlers = sigterm_as_interrupt()  # kept: a collected context manager puts the defaults back
    handlers.__enter__()
con.execute(f"SET threads={threads}")
t0 = time.monotonic()


def _watchdog():
    print("WATCHDOG: still running", flush=True)
    os._exit(9)


wd = threading.Timer(float(os.environ.get("LAB_WATCHDOG", "100")), _watchdog)
wd.daemon = True
wd.start()
if sys.platform == "win32":
    threading.Timer(1.0, lambda: signal.raise_signal(signal.SIGINT)).start()
else:
    threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
try:
    con.execute(f"SELECT count(*) FROM range({rows}) a(x) WHERE (x * 7) % 13 = 1").fetchall()
    print("query finished without interrupt", round(time.monotonic() - t0, 2), flush=True)
except BaseException as e:
    t1 = time.monotonic()
    print("interrupt seen after", round(t1 - t0, 2), type(e).__name__, flush=True)
    try:
        con.execute("SELECT 1").fetchall()
    except BaseException as e2:
        print("next statement raised", type(e2).__name__, e2, flush=True)
    print("next statement returned after", round(time.monotonic() - t1, 2), "s", flush=True)
    con.close()
    print("close returned after", round(time.monotonic() - t1, 2), "s", flush=True)
