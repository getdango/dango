"""dango/platform/cloud/ssh_streams.py

Read a remote command's stdout and stderr together, so neither can stall the other; and make a
long remote command print now and then, so a silent one is not mistaken for a dead connection.
"""

from __future__ import annotations

import threading
from typing import Any

_CHUNK = 32768

#: Seconds between the blank lines a :func:`keepalive` command prints.
KEEPALIVE_SECONDS = 30


def keepalive(command: str) -> str:
    """*command* (run in a subshell) printing a blank line every :data:`KEEPALIVE_SECONDS`.

    The command timeout limits how long stdout may stay silent (:func:`read_streams`), so a long
    copy that prints nothing would look like a dead connection and the client would stop waiting
    while the server carries on.  With these lines the timeout measures only a lost connection.

    The printer starts first, holds only stdout (and none of the command's own descriptors, such as
    a lock), and ends with the command, or within one interval of its shell being killed.  The
    command's exit status is kept, and its own lines are never split; blank lines may come before,
    between or after them, so callers match output lines by content, not by position.
    """
    seconds = KEEPALIVE_SECONDS
    return (
        f"( while sleep {seconds} </dev/null >/dev/null 2>&1; kill -0 $$ 2>/dev/null; do echo; done )"
        f" </dev/null 2>/dev/null & _ka=$!; ( {command}\n); _rc=$?; kill $_ka 2>/dev/null; exit $_rc"
    )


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
