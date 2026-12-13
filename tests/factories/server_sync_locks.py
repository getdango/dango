"""tests/factories/server_sync_locks.py

Run a server restore's sync-lock holder locally, and the `flock` command where the host has none.
"""

from __future__ import annotations

import contextlib
import shlex
import subprocess
import sys
from pathlib import Path

import dango

#: How the product names the server's interpreter; replaced by this one.
SERVER_PYTHON = "/srv/dango/venv/bin/python -I"
REPO_ROOT = Path(dango.__file__).resolve().parents[1]

#: ``flock [-s|-x] [-n | -w SECONDS] [-E CODE] FD`` for hosts without util-linux (macOS): the same
#: system call.  Like util-linux, a lock not taken in time exits 1, or CODE with ``-E``.
FLOCK_SHIM = f"""#!{sys.executable}
import fcntl, sys, time
args = sys.argv[1:]
op = fcntl.LOCK_SH if "-s" in args else fcntl.LOCK_EX
wait = 0.0 if "-n" in args else float(args[args.index("-w") + 1]) if "-w" in args else None
conflict = int(args[args.index("-E") + 1]) if "-E" in args else 1
if wait is None:
    fcntl.flock(int(args[-1]), op)
    sys.exit(0)
end = time.monotonic() + wait
while True:
    try:
        fcntl.flock(int(args[-1]), op | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= end:
            sys.exit(conflict)
        time.sleep(0.05)
"""


def local_command(command: str, pythonpath: Path = REPO_ROOT) -> str:
    """*command* with the server's interpreter replaced by this one, importing *pythonpath*."""
    python = f"env PYTHONPATH={shlex.quote(str(pythonpath))} {shlex.quote(sys.executable)}"
    return command.replace(SERVER_PYTHON, python)


class ShellProcess:
    """What ``SSHManager.start_command`` returns, over a local process."""

    def __init__(self, command: str, env: dict[str, str]) -> None:
        self.popen = subprocess.Popen(
            ["bash", "-c", command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            text=True,
        )

    def readline(self) -> str:
        assert self.popen.stdout is not None
        return self.popen.stdout.readline()

    def close_stdin(self) -> None:
        """What the server sees when the client closes, or the connection drops."""
        assert self.popen.stdin is not None
        with contextlib.suppress(OSError):
            self.popen.stdin.close()

    def wait(self, seconds: float) -> bool:
        try:
            self.popen.wait(seconds)
        except subprocess.TimeoutExpired:
            return False
        return True

    def close(self) -> None:
        assert self.popen.stdout is not None
        self.popen.stdout.close()


class HeldProcess:
    """A holder that answered "held", for fakes with no server files to lock."""

    def readline(self) -> str:
        return "DANGO-LOCKS held\n"

    def close_stdin(self) -> None:
        pass

    def wait(self, seconds: float) -> bool:
        return True

    def close(self) -> None:
        pass
