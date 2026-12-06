"""dango/platform/cloud/service_guard.py

Server-side restart guard for the client-driven steps that stop the site.

A server backup, restore, rollback or push stops dango-web (and Metabase) and starts them again
from the client.  If the client dies (laptop asleep, terminal closed, network lost), no client
code runs again and the site stays down.  The guard is a transient systemd timer on the server:
when it fires it waits until no Dango step is still running there, waits a quiet minute, then
starts dango-web (which starts Metabase).  The client re-arms it as steps complete (at most once
a minute) and disarms it once it has started the services itself, so the timer only fires after
GUARD_WINDOW without progress.  Guard failures are warnings, never errors.

Like ``upgrade_guard.py``, but with its own unit names, so neither command clears the other's.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING

from dango.logging import get_logger

if TYPE_CHECKING:
    from dango.platform.cloud.ssh import SSHManager

_logger = get_logger(__name__)

GUARD_PREFIX = "dango-service-guard"
GUARD_WINDOW = "10m"
#: Seconds between re-arms; far below GUARD_WINDOW, so a live client never lets it expire.
REARM_INTERVAL = 60.0
#: A Dango step still runs while any process's command line matches this (pgrep -f, ERE): every
#: server command Dango runs names /srv/dango, a backup or restore staging directory, or the
#: compose helper.  The brackets keep the pattern from matching the guard's own command line.
BUSY_PATTERN = "/srv/dang[o]|dango-backu[p]|dango-restor[e]|dango-compos[e]"
#: Checks 15 s apart without a running step before the start (a live client re-arms well
#: within that after a long step ends, which stops this guard).
QUIET_POLLS = 5
#: At most 2 hours of waiting for a step that never seems to end; then the site is started.
MAX_POLLS = 480

#: The script the timer runs (no single quotes: it is passed single-quoted to systemd-run).
GUARD_SCRIPT = (
    f"n=0; q=0; while [ $n -lt {MAX_POLLS} ]; do "
    f'if pgrep -f "{BUSY_PATTERN}" >/dev/null; then q=0; '
    f"else q=$((q+1)); [ $q -ge {QUIET_POLLS} ] && break; fi; "
    "n=$((n+1)); sleep 15; done; "
    "systemctl start dango-web"
)

#: Stops every guard timer and any fired, still-waiting guard service.
DISARM_ALL = (
    f"systemctl stop '{GUARD_PREFIX}-*.timer' '{GUARD_PREFIX}-*.service' 2>/dev/null; "
    f"systemctl reset-failed '{GUARD_PREFIX}-*' 2>/dev/null; true"
)

#: Exit 0 while a guard is armed or waiting: a backup, restore or push is running or died.
GUARD_PENDING_CMD = (
    f"systemctl list-units --no-legend --plain '{GUARD_PREFIX}-*' 2>/dev/null | grep -q ."
)

_ARM_FAILED = (
    "Could not arm the server-side restart guard; if this command is interrupted, run "
    "`dango remote repair` to start the site again."
)


def arm_command(unit: str) -> str:
    """Shell command that arms *unit* (collected by systemd once it has run or failed)."""
    return (
        f"systemd-run --collect --unit={unit} --on-active={GUARD_WINDOW} "
        f"/bin/sh -c '{GUARD_SCRIPT}'"
    )


class ServiceGuard:
    """Arm, re-arm and disarm the restart guard of one run."""

    def __init__(self, ssh: SSHManager, warnings: list[str]) -> None:
        self._ssh = ssh
        self._warnings = warnings
        self._run_id = uuid.uuid4().hex[:12]
        self._step = 0
        self._unit: str | None = None
        self._armed_at = 0.0
        self._active = False

    def arm(self) -> None:
        """Clear the guards of any earlier (dead) run, then arm this run's first one.

        An earlier run's guard must not fire in the middle of this run.
        """
        self._run(DISARM_ALL)
        self._active = True
        self._arm_next()

    def watch(self, callback: Callable[[str, str], None] | None) -> Callable[[str, str], None]:
        """Wrap a progress callback so each completed step re-arms the guard."""

        def on_progress(step: str, status: str) -> None:
            """Re-arm on a completed step, then pass the event on."""
            if status == "done":
                self.rearm()
            if callback is not None:
                callback(step, status)

        return on_progress

    def rearm(self) -> None:
        """Restart the window (rate-limited): arm a new unit first, then stop the old one.

        If the new unit cannot be armed, the old one is stopped too: left waiting, it could
        start the site while this live client is still restoring or pushing.
        """
        if not self._active or time.monotonic() - self._armed_at < REARM_INTERVAL:
            return
        previous = self._unit
        armed = self._arm_next()
        if previous is not None:
            self._run(f"systemctl stop '{previous}.timer' '{previous}.service' 2>/dev/null; true")
        if not armed:
            self._active = False

    def disarm(self) -> None:
        """Stop every guard unit (call once the client has started the services itself)."""
        self._active = False
        self._unit = None
        self._run(DISARM_ALL)

    def _arm_next(self) -> bool:
        self._step += 1
        unit = f"{GUARD_PREFIX}-{self._run_id}-{self._step}"
        armed = self._run(arm_command(unit))
        self._armed_at = time.monotonic()
        self._unit = unit if armed else None
        if not armed and _ARM_FAILED not in self._warnings:
            self._warnings.append(_ARM_FAILED)
        return armed

    def _run(self, command: str) -> bool:
        try:
            return bool(self._ssh.exec_command(command, timeout=30).success)
        except Exception:
            _logger.warning("service_guard_command_failed", exc_info=True)
            return False


def guard_pending(ssh: SSHManager) -> bool:
    """True when a restart guard is armed or waiting on the server (False if it cannot tell)."""
    try:
        return bool(ssh.exec_command(GUARD_PENDING_CMD, timeout=30).success)
    except Exception:
        return False
