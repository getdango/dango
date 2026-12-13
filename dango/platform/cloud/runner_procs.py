"""dango/platform/cloud/runner_procs.py

Shell functions that end a runner user's processes without touching other containers'.

``pkill -u <user>`` matches every process with that uid in every PID namespace, so it also kills
a container process that happens to run under the same number (images commonly run as 1000 or
1001, the uids the runners get). The functions here take the user's processes (``pgrep -u``,
effective uid) and leave out only one that is provably another container's: in this shell's user
namespace, and either in another PID namespace (a Docker container) or under another root
directory (a ``--pid=host`` container). A runner has no privileges, so it can get a PID namespace
or root of its own only inside a user namespace of its own, which is never left out. Everything
else counts, fail-closed: a process whose namespace or root cannot be read, and every process
when this shell's own namespaces cannot be read (as ``pkill -u`` did).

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
            # another container's process: host user namespace, and its own PID namespace or root
            "other_container() {",
            '  [ -n "$HOST_USER_NS" ] || return 1',
            f'  un=$(readlink "{PROC}/$1/ns/user" 2>/dev/null) || return 1',
            '  [ "$un" = "$HOST_USER_NS" ] || return 1',
            f'  if [ -n "$HOST_PID_NS" ] && pn=$(readlink "{PROC}/$1/ns/pid" 2>/dev/null)'
            ' && [ "$pn" != "$HOST_PID_NS" ]; then',
            "    return 0",
            "  fi",
            f'  [ -d "{PROC}/$1/root/" ] && ! [ "{PROC}/$1/root/" -ef / ]',
            "}",
            "runner_pids() {",
            '  for p in $(pgrep -u "$1" 2>/dev/null); do',
            '    other_container "$p" || echo "$p"',
            "  done",
            "}",
            "kill_runner() {",
            '  pids=$(runner_pids "$1")',
            f'  [ -z "$pids" ] || {KILL} $pids 2>/dev/null',
            "  return 0",
            "}",
        ]
    )
