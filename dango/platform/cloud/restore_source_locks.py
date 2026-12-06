"""dango/platform/cloud/restore_source_locks.py

Every source's sync lock, held on the server while a restore changes the project.

A restore over SSH is many separate commands, so a small process on the server holds the locks
(``every_source_sync_lock``, as the service user: nothing is made as root). It lets go when its
stdin closes, which is what both a finished restore and a dropped connection look like to it, and
the operating system lets go if it is killed. A copy command that is still running keeps it
waiting: those commands hold a shared lock on the restore's staging directory.

Imported by the laptop's CLI too, so it must import on Windows. The holder runs on Linux only.
"""

from __future__ import annotations

import shlex
import subprocess
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from dango.exceptions import CloudProvisioningError
from dango.logging import get_logger

if TYPE_CHECKING:
    from dango.platform.cloud.ssh import SSHManager

_logger = get_logger(__name__)

_MARK = "DANGO-LOCKS "
#: Seconds to wait for the holder to say whether it has the locks (it imports Dango first).
ANSWER_TIMEOUT = 120
#: Seconds to wait for the holder to end once its stdin is closed.
END_TIMEOUT = 30

_FULL_REFRESH = "If one ran during this restore, rows can be missing for good: run a full refresh of that source."
UNSUPPORTED_WARNING = (
    "The server's Dango does not lock syncs, so a sync running on the server could not be checked "
    f"for. {_FULL_REFRESH}"
)
UNCHECKED_WARNING = (
    "Syncs running on the server could not be checked for (the sync locks could not be taken). "
    f"{_FULL_REFRESH}"
)

#: Run with ``python -I -c`` on the server: ``PROJECT [STAGING]``. Sent as text, so it also works
#: on a server whose Dango has no sync locks, where it only says so.
HOLDER_SCRIPT = """\
import os, select, sys

def say(text):
    print("DANGO-LOCKS " + text, flush=True)

try:
    from pathlib import Path

    from dango.ingestion.source_lock import every_source_sync_lock
except ImportError:
    say("unsupported")
    sys.exit(0)
import fcntl

copying = os.open(sys.argv[2], os.O_RDONLY) if len(sys.argv) > 2 else None
with every_source_sync_lock(Path(sys.argv[1])) as refusal:
    if refusal is not None:
        say("busy " + " ".join(refusal.split()))
        sys.exit(0)
    try:
        say("held")
        while True:
            if select.select([0], [], [], 30)[0]:
                if not os.read(0, 4096):
                    break
            else:
                say("alive")  # sshd notices a client that is gone when this cannot be delivered
    except OSError:
        pass
    finally:
        if copying is not None:
            fcntl.flock(copying, fcntl.LOCK_EX)  # a copy that is still running
"""


class _Process(Protocol):
    def readline(self) -> str:
        """One line of its output; ``""`` at the end."""

    def close_stdin(self) -> None:
        """Tell it to let go."""

    def wait(self, seconds: float) -> bool:
        """True when it ended within *seconds*."""

    def close(self) -> None:
        """Close what is left of the connection to it."""


class _LocalProcess:
    """The holder as a child of a restore that runs on the server."""

    def __init__(self, argv: list[str]) -> None:
        self._popen = subprocess.Popen(
            argv,
            cwd="/",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def readline(self) -> str:
        """One line of its output; a holder that says nothing is terminated."""
        assert self._popen.stdout is not None
        give_up = threading.Timer(ANSWER_TIMEOUT, self._popen.terminate)
        give_up.start()
        try:
            return self._popen.stdout.readline()
        finally:
            give_up.cancel()

    def close_stdin(self) -> None:
        """Tell it to let go."""
        assert self._popen.stdin is not None
        self._popen.stdin.close()

    def wait(self, seconds: float) -> bool:
        """True when it ended within *seconds*."""
        try:
            self._popen.wait(seconds)
        except subprocess.TimeoutExpired:
            return False
        return True

    def close(self) -> None:
        """Close its output pipe."""
        assert self._popen.stdout is not None
        self._popen.stdout.close()


def _end(process: _Process) -> None:
    """Tell the holder to let go and give it a moment to do so. Never raises an ``Exception``."""
    for step in (process.close_stdin, lambda: process.wait(END_TIMEOUT), process.close):
        try:
            step()
        except Exception as exc:  # must not replace the restore's own outcome
            _logger.warning("restore_sync_locks_release_failed", error_type=type(exc).__name__)


class ServerSyncLocks:
    """What a restore holds. ``release`` may be called more than once."""

    def __init__(
        self, process: _Process | None = None, *, copy_prefix: str = "", warning: str | None = None
    ) -> None:
        self._process = process
        #: Put before every command that writes the project, so the locks outlast the command.
        self.copy_prefix = copy_prefix
        #: Why running syncs were not checked for, if they were not.
        self.warning = warning

    def release(self) -> None:
        """Let the locks go (after any copy still running); safe to repeat."""
        process, self._process = self._process, None
        if process is not None:
            _end(process)


def _answer(process: _Process) -> tuple[str, str]:
    """(word, rest) of the holder's first marked line; other output (log lines) is skipped."""
    for _ in range(200):
        line = process.readline()
        if not line:
            break
        if line.startswith(_MARK):
            word, _, rest = line[len(_MARK) :].strip().partition(" ")
            return word, rest
    return "", ""


def _hold(start: Callable[[], _Process], copy_prefix: str = "") -> ServerSyncLocks:
    """Refuse only when a lock is held by someone else; anything else lets the restore go on."""
    process: _Process | None = None
    word = rest = ""
    try:
        process = start()
        word, rest = _answer(process)
    except Exception as exc:
        _logger.warning("restore_sync_locks_unavailable", error_type=type(exc).__name__)
    except BaseException:
        if process is not None:
            _end(process)
        raise
    if word == "held":
        return ServerSyncLocks(process, copy_prefix=copy_prefix)
    if process is not None:
        _end(process)
    if word == "busy":
        raise CloudProvisioningError(f"On the server: {rest}")
    return ServerSyncLocks(
        warning=UNSUPPORTED_WARNING if word == "unsupported" else UNCHECKED_WARNING
    )


def hold_over_ssh(ssh: SSHManager, python: str, project_dir: str, staging: str) -> ServerSyncLocks:
    """Take the locks through *ssh*; *python* runs the server venv as the service user.

    *staging* is the restore's staging directory (its parent is root's alone, so the service
    user cannot swap it): root's copy commands and the holder meet on it.
    """
    command = f"{python} -c {shlex.quote(HOLDER_SCRIPT)} {shlex.quote(project_dir)} {shlex.quote(staging)}"
    return _hold(
        lambda: ssh.start_command(command, timeout=ANSWER_TIMEOUT),
        copy_prefix=f"exec 9<{shlex.quote(staging)} && flock -s 9 && ",
    )


def hold_on_server(argv: list[str]) -> ServerSyncLocks:
    """Take the locks from a restore running on the server; *argv* starts the holder."""
    return _hold(lambda: _LocalProcess(argv))


__all__ = [
    "HOLDER_SCRIPT",
    "UNCHECKED_WARNING",
    "UNSUPPORTED_WARNING",
    "ServerSyncLocks",
    "hold_on_server",
    "hold_over_ssh",
]
