"""dango/platform/cloud/ssh_streams.py

Read a remote command's stdout and stderr together, so neither can stall the other.
"""

from __future__ import annotations

import threading
from typing import Any

_CHUNK = 32768


def read_streams(stdout: Any, stderr: Any, timeout: float) -> tuple[str, str]:
    """Return everything a paramiko command wrote to *stdout* and *stderr*, decoded.

    The two streams share one channel window, which paramiko reopens only as the
    client reads: stderr left unread eventually stops the remote command, and
    with it stdout.  stderr is therefore read in a thread.

    The channel timeout remains a limit on how long stdout may stay silent;
    stderr may be silent for longer while stdout is still being written.

    Raises:
        OSError: Including ``TimeoutError``, as raised by the channel reads.
        paramiko.SSHException: As raised by the channel reads.
    """
    errors = bytearray()
    failure: list[BaseException] = []
    abandoned = threading.Event()

    def drain() -> None:
        """Collect stderr until it ends or the caller gives up."""
        try:
            while not abandoned.is_set():
                try:
                    chunk = stderr.read(_CHUNK)
                except TimeoutError:
                    continue  # a sized read keeps what it already received
                errors.extend(chunk)
                if len(chunk) < _CHUNK:  # a sized read is short only at end of stream
                    return
        except BaseException as exc:  # re-raised in the calling thread
            failure.append(exc)

    reader = threading.Thread(target=drain, name="ssh-stderr-drain", daemon=True)
    reader.start()
    try:
        output = stdout.read()
        reader.join(timeout)  # stdout has ended, so the rest of stderr has arrived
        if reader.is_alive():
            raise TimeoutError
    finally:
        abandoned.set()  # after a failure the thread stops at its next read
    if failure:
        raise failure[0]
    return output.decode("utf-8", errors="replace"), errors.decode("utf-8", errors="replace")
