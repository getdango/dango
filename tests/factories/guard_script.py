"""tests/factories/guard_script.py

Runs the restart guard's script (``service_guard.guard_script``) with stub ``pgrep``, ``sleep`` and
``systemctl`` and a fake ``/proc``: a running copy and a restore's sync-lock holder.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

STAGING = "/srv/dango/.restore/dango-restore-staging-abcd1234"
#: The process ids the stub ``pgrep`` prints for each answer: a copy is a running step; the
#: sync-lock holder (its ``bash -c`` wrapper and its Python) only waits.
PIDS = {"quiet": "", "busy": "101", "holder": "202 203", "holder+busy": "202 203 101"}


def holder_command() -> str:
    """The command a restore over SSH starts to hold the sync locks (as ``hold_over_ssh`` sends it)."""
    from dango.platform.cloud.backup import SERVICE_PYTHON
    from dango.platform.cloud.restore_source_locks import hold_over_ssh

    ssh = MagicMock()
    ssh.start_command.side_effect = OSError("no server")  # the restore then goes on unchecked
    hold_over_ssh(ssh, SERVICE_PYTHON, "/srv/dango/project", STAGING)
    command: str = ssh.start_command.call_args.args[0]
    return command


def command_lines() -> dict[int, list[str]]:
    """argv of each fake process: 101 a running copy, 202/203 the lock holder."""
    from dango.platform.cloud.backup_restore import restore_file_cmd
    from dango.platform.cloud.restore_source_locks import HOLDER_SCRIPT

    copy = restore_file_cmd(f"{STAGING}/data/x.db", "/srv/dango/project/data/x.db")
    python = ["/srv/dango/venv/bin/python", "-I", "-c", HOLDER_SCRIPT]
    return {
        101: ["bash", "-c", f"exec 9<{STAGING} && flock -s 9 && {copy}"],
        202: ["bash", "-c", holder_command()],
        203: [*python, "/srv/dango/project", STAGING],
    }


def run_script(
    tmp_path: Path,
    pgrep_answers: list[str],
    *,
    always_busy: bool = False,
    then: str = "quiet",
    script: str = "",
) -> tuple[list[str], list[str]]:
    """Run the guard script with stub ``pgrep``/``sleep``/``systemctl`` and a fake ``/proc``.

    *pgrep_answers* is consumed one per ``pgrep`` call (a key of ``PIDS``: "busy" = a step is
    running, "holder" = only the sync-lock holder is alive); once it is used up every call
    answers *then* (with *always_busy*, every call answers "busy").  Like the real ``pgrep``, the
    stub prints the matching ids and exits 0 only if there is one.  The marker goes to
    ``tmp_path/fired``; ``systemctl`` notes in ``tmp_path/marker_at_start`` whether it was there
    when the site was started.  Returns (pgrep calls, systemctl calls).
    """
    from dango.platform.cloud.service_guard import guard_script

    marker = tmp_path / "fired"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    proc = tmp_path / "proc"
    for pid, argv in command_lines().items():
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
    answers = tmp_path / "answers"
    answers.write_text("".join(f"{a}\n" for a in pgrep_answers), encoding="utf-8")
    log = tmp_path / "log"
    stubs = {
        "pgrep": (
            f'echo "pgrep $*" >> "{log}"\npids=\n'
            + (
                f"pids='{PIDS['busy']}'\n"
                if always_busy
                else (
                    f'first=$(head -n 1 "{answers}")\n'
                    f'tail -n +2 "{answers}" > "{answers}.n"; mv "{answers}.n" "{answers}"\n'
                    + "".join(
                        f"[ \"${{first:-{then}}}\" = '{k}' ] && pids='{v}'\n"
                        for k, v in PIDS.items()
                    )
                )
            )
            + 'for p in $pids; do echo "$p"; done\n[ -n "$pids" ]\n'
        ),
        "sleep": f'echo "sleep $*" >> "{log}"\n',
        "systemctl": (
            f'echo "systemctl $*" >> "{log}"\n'
            f'if [ -e "{marker}" ]; then echo yes > "{tmp_path}/marker_at_start"; fi\n'
        ),
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    command = (script or guard_script(str(marker))).replace("/proc/", f"{proc}/")
    subprocess.run(["/bin/sh", "-c", command], env=env, check=True, timeout=60)
    lines = log.read_text(encoding="utf-8").splitlines()
    return (
        [line for line in lines if line.startswith("pgrep ")],
        [line for line in lines if line.startswith("systemctl ")],
    )
