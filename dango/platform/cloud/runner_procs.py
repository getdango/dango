"""dango/platform/cloud/runner_procs.py

Shell functions that end a runner user's processes without touching other containers'.

``pkill -u <user>`` matches every process with that uid in every PID namespace, so it also kills
a container process that happens to run under the same number (images commonly run as 1000 or
1001, the uids the runners get). The functions here pick the user's processes (``pgrep -u``,
effective uid) that are either in this shell's PID namespace or in a user namespace other than
this shell's. A Docker container shares the host user namespace and has its own PID namespace, so
it is left alone. A namespace a runner makes for itself needs a user namespace of its own (it has
no privileges), so such a process is still selected. When the shell's own namespaces cannot be
read, every process of the user is selected, as ``pkill -u`` did.

Server-only code: the shell runs on the Ubuntu server, as root.
"""

from __future__ import annotations

PROC = "/proc"
#: The signal command: procps ``kill`` (the package ``pgrep`` comes from), not the shell builtin.
KILL = "env kill -KILL"


def functions() -> str:
    """Shell defining ``runner_pids <user>`` (one pid per line) and ``kill_runner <user>``."""
    return "\n".join(
        [
            f"HOST_PID_NS=$(readlink {PROC}/self/ns/pid 2>/dev/null) || HOST_PID_NS=",
            f"HOST_USER_NS=$(readlink {PROC}/self/ns/user 2>/dev/null) || HOST_USER_NS=",
            "runner_pids() {",
            '  for p in $(pgrep -u "$1" 2>/dev/null); do',
            '    if [ -n "$HOST_PID_NS" ]; then',
            f'      pn=$(readlink "{PROC}/$p/ns/pid" 2>/dev/null) || continue',
            f'      un=$(readlink "{PROC}/$p/ns/user" 2>/dev/null) || continue',
            '      [ "$pn" = "$HOST_PID_NS" ] || [ "$un" != "$HOST_USER_NS" ] || continue',
            "    fi",
            '    echo "$p"',
            "  done",
            "}",
            "kill_runner() {",
            '  pids=$(runner_pids "$1")',
            f'  [ -z "$pids" ] || {KILL} $pids 2>/dev/null',
            "  return 0",
            "}",
        ]
    )
