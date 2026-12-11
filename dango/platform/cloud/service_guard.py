"""dango/platform/cloud/service_guard.py

Server-side restart guard for the client-driven steps that stop the site.

A server backup, restore, rollback or push stops dango-web (and Metabase) and starts them again
from the client.  If the client dies (laptop asleep, terminal closed, network lost), no client
code runs again and the site stays down.  The guard is a transient systemd timer on the server:
when it fires it waits until no Dango step is still running there, waits a quiet minute, writes
a marker naming its run, then starts dango-web (which starts Metabase).  The client re-arms it at
each progress event (at most once a minute) and disarms it once it has started the services
itself, so the timer only fires after GUARD_WINDOW without progress.  Guard failures are warnings.

A client that was only paused (a laptop that slept) can wake up after the guard fired.  It must
not go on copying files under the running site, so at every progress event, and right before a
restore copies files, it checks for its run's marker and stops with ServiceGuardFiredError.

Like ``upgrade_guard.py``, but with its own unit names, so neither command clears the other's.
"""

from __future__ import annotations

import shlex
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING

from dango.exceptions import CloudProvisioningError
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
#: A restore's staging directories (``backup.restore_from_archive``), as a shell glob: its copy
#: commands hold a shared ``flock`` on theirs while they run.  The brackets keep the guard's own
#: command line from matching BUSY_PATTERN.
STAGING_PATTERN = "/srv/dang[o]/.restor[e]/dango-restor[e]-staging-*"

#: The guard writes ``<FIRED_DIR>/<GUARD_PREFIX>-fired-<run id>`` just before it starts the site
#: (tmpfs: a reboot clears it).
FIRED_DIR = "/run"

#: Exit 0 while a Dango step runs outside dango-web (whose own process also names /srv/dango).
#: Under cgroup v2, a process of the dango-web unit has ``.../dango-web.service`` in its cgroup.
BUSY_OUTSIDE_WEB_CMD = (
    f'for p in $(pgrep -f "{BUSY_PATTERN}"); do '
    "grep -qs '/dango-web.service$' /proc/$p/cgroup || exit 0; done; exit 1"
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


#: What the marker check prints when the guard fired.  A word, not just an exit status: only a
#: positive answer stops the client.
FIRED_WORD = "dango-guard-fired"


def fired_check_cmd(marker: str) -> str:
    """Prints FIRED_WORD when *marker* exists, nothing otherwise."""
    return f"if [ -e {shlex.quote(marker)} ]; then echo {FIRED_WORD}; fi"


def fired_in(result: object) -> bool:
    """True when a command's output starts with FIRED_WORD (see ``ServiceGuard.guarded``)."""
    stdout = getattr(result, "stdout", "")
    lines = stdout.splitlines() if isinstance(stdout, str) else []
    return bool(lines) and lines[0].strip() == FIRED_WORD


_PAUSED = (
    "The server started the site again while this command was paused (for example, while the "
    "computer was asleep), so Dango stopped here"
)
_NEXT = "Check the site with `dango remote status`, then run the command again."
FIRED_MESSAGE = (
    f"{_PAUSED} and made no further changes. Steps before the pause may have finished. {_NEXT}"
)
FIRED_PARTLY_APPLIED_MESSAGE = (
    f"{_PAUSED}. The restore may be only partly applied (for example, the project files "
    f"restored but not Metabase). {_NEXT}"
)


class ServiceGuardFiredError(CloudProvisioningError):
    """The guard started the site while this (paused) client was still running its steps."""

    def __init__(self, extra: str = "", *, partly_applied: bool = False) -> None:
        self.extra = extra
        self.partly_applied = partly_applied
        lead = FIRED_PARTLY_APPLIED_MESSAGE if partly_applied else FIRED_MESSAGE
        super().__init__(f"{lead} {extra}".strip())


def fired_path(run_id: str) -> str:
    """Marker the guard of run *run_id* writes just before it starts the site."""
    return f"{FIRED_DIR}/{GUARD_PREFIX}-fired-{run_id}"


#: Exit status of :func:`copy_busy_cmd` while a restore copy holds its staging directory.
COPY_BUSY_EXIT = 75


def copy_busy_cmd(pattern: str) -> str:
    """Shell command: exit :data:`COPY_BUSY_EXIT` at once if a copy holds a directory matching
    *pattern*, 0 if none does (without waiting).  For a command that would start the site
    (``dango remote repair``) and must not do so beside a restore copy still running."""
    return (
        f'for d in {pattern}; do [ -d "$d" ] || continue; '
        f'flock -x -n 8 8<"$d" || exit {COPY_BUSY_EXIT}; done; exit 0'
    )


def restore_copy_refusal(ssh: SSHManager) -> str | None:
    """Why the site must not be started now (a restore copy holds staging), else ``None``.

    For ``dango remote repair``: a restore whose client stopped waiting leaves the site stopped
    until its copy ends, since writes made earlier go to files about to be replaced.  The check does
    not wait; a check that cannot run refuses too.
    """
    result = ssh.exec_command(copy_busy_cmd(STAGING_PATTERN), timeout=30)
    if result.exit_code == 0:
        return None
    if result.exit_code == COPY_BUSY_EXIT:
        return (
            "A restore is still copying files on the server. Nothing was changed: starting the "
            "site now could lose writes. Run this again once the copy has ended (if the restore "
            "left its restart guard armed, the server starts the site by itself then)."
        )
    return (
        "Could not check for a restore still copying files on the server "
        f"(exit {result.exit_code}: {result.stderr.strip()}). Nothing was changed."
    )


def copy_wait_cmd(pattern: str) -> str:
    """Shell text that waits until no copy holds its lock on a directory matching *pattern*.

    No time limit: a restore copy still running past the busy-loop's cap would otherwise have the
    site started beside files it is still replacing.  A directory nobody holds (a leftover) passes
    at once; the lock is let go as soon as it is taken.
    """
    return f'for d in {pattern}; do [ -d "$d" ] && flock -x 8 8<"$d"; done;'


def guard_script(marker: str) -> str:
    """The script the timer runs (no single quotes: it is passed single-quoted to systemd-run).

    A restore's sync-lock holder (``restore_source_locks``, every process of it has DANGO-LOCKS in
    its command line) does not count: it only waits, and lives as long as a paused client's
    connection. A copy it waits for still counts.  Before the start, it also waits for any restore
    copy that still holds its lock on staging, past the cap (``copy_wait_cmd``).
    """
    return (
        f"n=0; q=0; while [ $n -lt {MAX_POLLS} ]; do "
        f'b=0; for p in $(pgrep -f "{BUSY_PATTERN}"); do '
        'grep -qs "DANGO-LOCK[S]" /proc/$p/cmdline || b=1; done; '
        "if [ $b = 1 ]; then q=0; "
        f"else q=$((q+1)); [ $q -ge {QUIET_POLLS} ] && break; fi; "
        "n=$((n+1)); sleep 15; done; "
        f"{copy_wait_cmd(STAGING_PATTERN)} "
        f": > {marker}; systemctl start dango-web"
    )


def arm_command(unit: str, marker: str) -> str:
    """Shell command that arms *unit* (collected by systemd once it has run or failed)."""
    return (
        f"systemd-run --collect --unit={unit} --on-active={GUARD_WINDOW} "
        f"/bin/sh -c '{guard_script(marker)}'"
    )


class ServiceGuard:
    """Arm, re-arm and disarm the restart guard of one run."""

    def __init__(self, ssh: SSHManager, warnings: list[str]) -> None:
        self._ssh = ssh
        self._warnings = warnings
        self._run_id = uuid.uuid4().hex[:12]
        self.marker = fired_path(self._run_id)
        self._step = 0
        self._unit: str | None = None
        self._armed_at = 0.0
        self._armed_wall = 0.0
        self._active = False  # re-arming
        self._watching = False  # checking for the marker (until the client's own start)

    def arm(self) -> None:
        """Clear the guards of any earlier (dead) run, then arm this run's first one.

        An earlier run's guard must not fire in the middle of this run.
        """
        self._run(DISARM_ALL)
        self._active = True
        self._watching = True
        self._arm_next()

    def watch(self, callback: Callable[[str, str], None] | None) -> Callable[[str, str], None]:
        """Wrap a progress callback: each event is a checkpoint, then it is passed on.

        From ``start_services`` on, the client starts the site itself, so a fired guard no longer
        matters and is not checked.
        """

        def on_progress(step: str, status: str) -> None:
            """Checkpoint (re-arm, check the marker), then pass the event on."""
            if step == "start_services":
                self._watching = False
            else:
                self.checkpoint()
            if callback is not None:
                callback(step, status)

        return on_progress

    def checkpoint(self) -> None:
        """Re-arm if due, then raise ServiceGuardFiredError if this run's guard started the site.

        Re-arming first stops the old unit, so a guard still in its quiet minute can no longer
        start the site once the marker was found missing.
        """
        if not self._watching:
            return
        self.rearm()
        if self._fired():  # every later checkpoint raises again, even if this one is caught
            raise ServiceGuardFiredError

    def guarded(self, command: str) -> str:
        """*command* with this run's marker check in front, in the same server command.

        If the guard has fired, it prints FIRED_WORD and exits before *command* runs: no gap
        between the check and the change (test the result with ``fired_in``).
        """
        return (
            f"if [ -e {shlex.quote(self.marker)} ]; then echo {FIRED_WORD}; exit 3; fi; {command}"
        )

    def _fired(self) -> bool:
        try:
            result = self._ssh.exec_command(fired_check_cmd(self.marker), timeout=30)
        except Exception:
            _logger.warning("service_guard_command_failed", exc_info=True)
            return False  # cannot tell; a lost connection fails the next step anyway
        return fired_in(result)

    def rearm(self) -> None:
        """Restart the window (rate-limited): arm a new unit first, then stop the old one.

        If the new unit cannot be armed, the old one is stopped too: left waiting, it could
        start the site while this live client is still restoring or pushing.  Due when either
        clock says REARM_INTERVAL has passed: the monotonic clock may not count a laptop's sleep.
        """
        if not self._active or not self._rearm_due():
            return
        previous = self._unit
        armed = self._arm_next()
        if previous is not None:
            self._run(f"systemctl stop '{previous}.timer' '{previous}.service' 2>/dev/null; true")
        if not armed:
            self._active = False

    @property
    def armed(self) -> bool:
        """True while a guard unit of this run is armed (it will start the site if left)."""
        return self._active and self._unit is not None

    def disarm(self) -> None:
        """Stop every guard unit and drop this run's marker (once the client started the site)."""
        self._active = False
        self._watching = False
        self._unit = None
        self._run(f"{DISARM_ALL}; rm -f {shlex.quote(self.marker)}")

    def _rearm_due(self) -> bool:
        wall = time.time() - self._armed_wall
        return time.monotonic() - self._armed_at >= REARM_INTERVAL or not 0 <= wall < REARM_INTERVAL

    def _arm_next(self) -> bool:
        self._step += 1
        unit = f"{GUARD_PREFIX}-{self._run_id}-{self._step}"
        armed = self._run(arm_command(unit, self.marker))
        self._armed_at = time.monotonic()
        self._armed_wall = time.time()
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


def step_running_outside_web(ssh: SSHManager) -> bool:
    """True when a Dango step (not dango-web or its children) is running on the server."""
    return bool(ssh.exec_command(BUSY_OUTSIDE_WEB_CMD, timeout=30).success)


def guard_pending(ssh: SSHManager) -> bool:
    """True when a restart guard is armed or waiting on the server (False if it cannot tell)."""
    try:
        return bool(ssh.exec_command(GUARD_PENDING_CMD, timeout=30).success)
    except Exception:
        return False
