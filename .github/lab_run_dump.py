""".github/lab_run_dump.py

TEMPORARY (M7 lab, not to be merged): run a command; if it is still running after SECONDS, print
py-spy's native stacks of it and of its children, then kill it.

usage: python .github/lab_run_dump.py SECONDS -- COMMAND...
"""

import subprocess
import sys

seconds = float(sys.argv[1])
proc = subprocess.Popen(sys.argv[3:])
try:
    proc.wait(timeout=seconds)
    print(f"exit {proc.returncode}", flush=True)
except subprocess.TimeoutExpired:
    print(f"HUNG after {seconds} s: py-spy dump --native", flush=True)
    dump = subprocess.run(
        ["py-spy", "dump", "--native", "--pid", str(proc.pid)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    print(dump.stdout[-12000:], dump.stderr[-2000:], flush=True)
    proc.kill()
    proc.wait()
