"""dango/utils/port_advice.py

What to tell someone whose port is taken: commands this computer has, and the warning not to
stop Docker. Used by `dango start` (`cli/`) and the shared Docker startup (`platform/`).
Runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import shutil
import sys

_NOT_DOCKER = (
    "If the program is Docker (com.docker.backend, wslrelay or vpnkit), do not stop it: "
    "run dango stop in the other Dango project, or stop that container, instead."
)


def port_cleanup_lines(ports: list[int]) -> list[str]:
    """Advice for freeing *ports* by hand, using commands this computer has."""
    if sys.platform == "win32":
        return [
            *(f'netstat -ano | findstr /C:":{port} "' for port in ports),
            'tasklist /FI "PID eq <PID>"   (<PID> is the last column above; shows the program)',
            "taskkill /PID <PID> /F",
            _NOT_DOCKER,
        ]
    if shutil.which("lsof"):
        return [*(f"lsof -ti :{port} | xargs kill -9" for port in ports), _NOT_DOCKER]
    if shutil.which("ss"):
        return [
            *(f"ss -ltnp 'sport = :{port}'" for port in ports),
            "kill <PID>   (<PID> is the pid= value above)",
            _NOT_DOCKER,
        ]
    return [f"Close the program using port {port}" for port in ports]
