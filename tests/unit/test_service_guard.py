"""tests/unit/test_service_guard.py

The server-side restart guard: its commands, its wait-then-start script, and its checkpoints.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dango.platform.cloud.ssh import CommandResult

pytestmark = pytest.mark.unit


# ---- the script the timer runs on the server ----------------------------------------------


def _run_script(
    tmp_path: Path, pgrep_answers: list[str], *, always_busy: bool = False, script: str = ""
) -> tuple[list[str], list[str]]:
    """Run the guard script with stub ``pgrep``/``sleep``/``systemctl``.

    *pgrep_answers* is consumed one per ``pgrep`` call ("busy" = a step is running); once it is
    used up every call answers "quiet" (with *always_busy*, every call answers "busy").  The
    marker goes to ``tmp_path/fired``; ``systemctl`` notes in ``tmp_path/marker_at_start``
    whether it was there when the site was started.  Returns (pgrep calls, systemctl calls).
    """
    from dango.platform.cloud.service_guard import guard_script

    marker = tmp_path / "fired"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    answers = tmp_path / "answers"
    answers.write_text("".join(f"{a}\n" for a in pgrep_answers), encoding="utf-8")
    log = tmp_path / "log"
    stubs = {
        "pgrep": (
            f'echo "pgrep $*" >> "{log}"\n'
            + (
                "exit 0\n"
                if always_busy
                else (
                    f'first=$(head -n 1 "{answers}")\n'
                    f'tail -n +2 "{answers}" > "{answers}.n"; mv "{answers}.n" "{answers}"\n'
                    '[ "$first" = busy ]\n'
                )
            )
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
    command = script or guard_script(str(marker))
    subprocess.run(["/bin/sh", "-c", command], env=env, check=True, timeout=60)
    lines = log.read_text(encoding="utf-8").splitlines()
    return (
        [line for line in lines if line.startswith("pgrep ")],
        [line for line in lines if line.startswith("systemctl ")],
    )


def test_the_script_starts_dango_web_once_after_a_quiet_minute(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import QUIET_POLLS

    pgrep, systemctl = _run_script(tmp_path, ["busy", "busy", "busy"])
    assert systemctl == ["systemctl start dango-web"]
    assert len(pgrep) == 3 + QUIET_POLLS, "it must see no step for QUIET_POLLS checks in a row"
    assert QUIET_POLLS * 15 >= 60


def test_the_script_writes_its_marker_before_it_starts_the_site(tmp_path: Path) -> None:
    """A client that wakes up later finds the marker and stops before its next step."""
    _run_script(tmp_path, [])
    assert (tmp_path / "fired").exists()
    assert (tmp_path / "marker_at_start").read_text(encoding="utf-8").strip() == "yes"


def test_a_step_seen_again_restarts_the_quiet_count(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import QUIET_POLLS

    pgrep, systemctl = _run_script(tmp_path, ["busy", "quiet", "quiet", "busy"])
    assert systemctl == ["systemctl start dango-web"]
    assert len(pgrep) == 4 + QUIET_POLLS


def test_a_step_that_never_ends_gets_two_hours_then_the_site_starts(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import MAX_POLLS, guard_script

    assert MAX_POLLS * 15 == 2 * 60 * 60
    cap = f"[ $n -lt {MAX_POLLS} ]"
    script = guard_script(str(tmp_path / "fired"))
    assert script.count(cap) == 1
    # Run with a cap of 40 checks instead of 480 (same loop; keeps the test fast).
    short = script.replace(cap, "[ $n -lt 40 ]")
    pgrep, systemctl = _run_script(tmp_path, [], always_busy=True, script=short)
    assert len(pgrep) == 40
    assert systemctl == ["systemctl start dango-web"]


def test_the_arm_command_hands_the_script_to_systemd_run_unchanged() -> None:
    from dango.platform.cloud.service_guard import (
        GUARD_WINDOW,
        arm_command,
        fired_path,
        guard_script,
    )

    marker = fired_path("abc123")
    argv = shlex.split(arm_command("dango-service-guard-x-1", marker))
    assert argv[:4] == [
        "systemd-run",
        "--collect",
        "--unit=dango-service-guard-x-1",
        f"--on-active={GUARD_WINDOW}",
    ]
    assert argv[4:] == ["/bin/sh", "-c", guard_script(marker)]
    assert "'" not in guard_script(marker)
    assert marker == "/run/dango-service-guard-fired-abc123"


# ---- what counts as "a Dango step is still running" ---------------------------------------


def _busy_command_lines() -> list[str]:
    from dango.platform.cloud.backup_restore import restore_file_cmd
    from dango.platform.cloud.deployer import DBT_PROJECT_DIR, VENV_BIN

    staging = "/srv/dango/.restore/dango-restore-staging-abcd1234"
    return [
        "bash -c " + restore_file_cmd(f"{staging}/data/x.db", "/srv/dango/project/data/x.db"),
        "tar -czf - -C /tmp/dango-backup.Ab12Cd34 .",
        "cp -a /tmp/dango-backup.Ab12Cd34/manifest.json /tmp/x",
        "chown -R dango:dango /srv/dango/project",
        "rsync --server -logDtpre.iLsfxCIvu --delete . /srv/dango/project/dbt/models/",
        f"sudo -u dango -H {VENV_BIN}/dbt run --project-dir {DBT_PROJECT_DIR}",
        "runuser -u dango -- /srv/dango/venv/bin/python -I -c import duckdb",
        "sudo -n dango-compose stop metabase",
        "/srv/dango/venv/bin/python -m dango.platform.cloud.scheduled_backup",
    ]


def _quiet_command_lines() -> list[str]:
    from dango.platform.cloud.service_guard import (
        BUSY_OUTSIDE_WEB_CMD,
        fired_path,
        guard_script,
    )

    return [
        f"/bin/sh -c {guard_script(fired_path('abc123'))}",
        f"bash -c {BUSY_OUTSIDE_WEB_CMD}",
        "sleep 15",
        "systemctl start dango-web",
        "sshd: root@notty",
        "/usr/bin/caddy run --environ --config /etc/caddy/Caddyfile",
        "java -XX:+UseG1GC -jar /app/metabase.jar",
        "/usr/bin/dockerd -H fd:// --containerd=/run/containerd/containerd.sock",
        "-bash",
    ]


def test_every_dango_step_command_line_counts_as_busy() -> None:
    from dango.platform.cloud.service_guard import BUSY_PATTERN

    for line in _busy_command_lines():
        assert re.search(BUSY_PATTERN, line), line


def test_the_guard_itself_and_long_running_services_do_not_count() -> None:
    from dango.platform.cloud.service_guard import BUSY_PATTERN

    for line in _quiet_command_lines():
        assert not re.search(BUSY_PATTERN, line), line


def _busy_outside_web(tmp_path: Path, cgroups: dict[int, str]) -> bool:
    """Run BUSY_OUTSIDE_WEB_CMD with a stub ``pgrep`` and a fake ``/proc`` under *tmp_path*."""
    from dango.platform.cloud.service_guard import BUSY_OUTSIDE_WEB_CMD

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pgrep = bin_dir / "pgrep"
    pids = " ".join(str(p) for p in cgroups)
    pgrep.write_text(f"#!/bin/sh\nfor p in {pids}; do echo $p; done\n", encoding="utf-8")
    pgrep.chmod(0o755)
    for pid, cgroup in cgroups.items():
        (tmp_path / "proc" / str(pid)).mkdir(parents=True)
        (tmp_path / "proc" / str(pid) / "cgroup").write_text(f"0::{cgroup}\n", encoding="utf-8")
    command = BUSY_OUTSIDE_WEB_CMD.replace("/proc/", f"{tmp_path}/proc/")
    assert command != BUSY_OUTSIDE_WEB_CMD
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    done = subprocess.run(["/bin/sh", "-c", command], env=env, check=False, timeout=30)
    return done.returncode == 0


def test_a_step_outside_dango_web_counts_as_busy(tmp_path: Path) -> None:
    assert _busy_outside_web(
        tmp_path,
        {11: "/system.slice/dango-web.service", 12: "/user.slice/user-0.slice/session-3.scope"},
    )


def test_dango_web_and_its_children_alone_do_not_count(tmp_path: Path) -> None:
    """dango-web runs from /srv/dango too, and its scheduler's syncs live in its cgroup."""
    assert not _busy_outside_web(
        tmp_path,
        {11: "/system.slice/dango-web.service", 13: "/system.slice/dango-web.service"},
    )


def test_nothing_running_does_not_count(tmp_path: Path) -> None:
    assert not _busy_outside_web(tmp_path, {})


# ---- arming, checkpoints and disarming over SSH --------------------------------------------


class _Ssh:
    """Records commands; commands containing a string in *fail* exit 1.

    The marker check answers "fired" only when *fired* is set.
    """

    def __init__(self, fail: tuple[str, ...] = (), *, fired: bool = False) -> None:
        self.commands: list[str] = []
        self.fail = fail
        self.fired = fired

    def exec_command(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        if command.startswith("if [ -e "):
            word = "dango-guard-fired\n" if self.fired else ""
            return CommandResult(stdout=word, stderr="", exit_code=0)
        code = 1 if any(f in command for f in self.fail) else 0
        return CommandResult(stdout="", stderr="", exit_code=code)


def _units(commands: list[str]) -> list[str]:
    return [m.group(1) for c in commands if (m := re.search(r"--unit=(\S+)", c))]


class _Clock:
    """Patched ``time.monotonic`` and ``time.time``: both read ``now`` (+ ``wall_jump``)."""

    def __init__(self) -> None:
        self.now = 0.0
        self.wall_jump = 0.0

    def __enter__(self) -> _Clock:
        from dango.platform.cloud import service_guard as sg

        self._patches = [
            patch.object(sg.time, "monotonic", side_effect=lambda: self.now),
            patch.object(sg.time, "time", side_effect=lambda: self.now + self.wall_jump),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        for p in self._patches:
            p.stop()


def test_arm_clears_earlier_guards_then_arms_one() -> None:
    from dango.platform.cloud.service_guard import GUARD_PREFIX, ServiceGuard

    ssh = _Ssh()
    ServiceGuard(ssh, []).arm()
    assert f"'{GUARD_PREFIX}-*.timer'" in ssh.commands[0]
    assert ssh.commands[0].startswith("systemctl stop ")
    assert len(_units(ssh.commands)) == 1
    assert _units(ssh.commands)[0].startswith(f"{GUARD_PREFIX}-")


def test_a_progress_event_after_the_interval_rearms_new_unit_first_then_stops_the_old() -> None:
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    seen: list[tuple[str, str]] = []
    with _Clock() as clock:
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        callback = guard.watch(lambda s, st: seen.append((s, st)))
        clock.now = 1.0
        callback("restore_files", "running")  # within the interval: no re-arm
        assert len(_units(ssh.commands)) == 1
        clock.now = sg.REARM_INTERVAL + 1
        callback("restore_files", "done")
    first, second = _units(ssh.commands)
    assert first != second
    stop_old = next(i for i, c in enumerate(ssh.commands) if f"'{first}.service'" in c)
    arm_new = next(i for i, c in enumerate(ssh.commands) if f"--unit={second}" in c)
    assert arm_new < stop_old
    assert seen == [("restore_files", "running"), ("restore_files", "done")]


def test_rearming_is_rate_limited() -> None:
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    with _Clock():
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        callback = guard.watch(None)
        for _ in range(20):
            callback("step", "done")
    assert len(_units(ssh.commands)) == 1


def test_a_jump_of_the_wall_clock_alone_rearms() -> None:
    """The monotonic clock may not count a laptop's sleep; the wall clock does."""
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    with _Clock() as clock:
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        clock.wall_jump = 15 * 60.0  # slept 15 minutes; monotonic did not move
        guard.watch(None)("restore_files", "running")
    assert len(_units(ssh.commands)) == 2


def test_a_failed_rearm_stops_the_old_guard_and_warns() -> None:
    """An old guard that keeps waiting could fire while this live client continues."""
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    warnings: list[str] = []
    with _Clock() as clock:
        guard = sg.ServiceGuard(ssh, warnings)
        guard.arm()
        (first,) = _units(ssh.commands)
        ssh.fail = ("systemd-run",)
        clock.now = sg.REARM_INTERVAL + 1
        guard.watch(None)("restore_files", "done")
    assert any(f"'{first}.service'" in c and c.startswith("systemctl stop") for c in ssh.commands)
    assert len(warnings) == 1 and "dango remote repair" in warnings[0]


def test_a_failed_arm_is_a_warning_not_an_error() -> None:
    from dango.platform.cloud.service_guard import ServiceGuard

    warnings: list[str] = []
    ServiceGuard(_Ssh(fail=("systemd-run",)), warnings).arm()
    assert len(warnings) == 1 and "dango remote repair" in warnings[0]


def test_only_the_word_counts_as_fired_not_a_bare_success() -> None:
    """An SSH layer that answers success with no output must not stop a healthy run."""
    from dango.platform.cloud.service_guard import ServiceGuard

    ssh: Any = MagicMock()
    ssh.exec_command.return_value = CommandResult(stdout="", stderr="", exit_code=0)
    guard = ServiceGuard(ssh, [])
    guard.arm()
    guard.watch(None)("restore_files", "running")  # no ServiceGuardFiredError


@pytest.mark.parametrize(
    ("stdout", "fired"),
    [
        ("dango-guard-fired\n", True),
        ("dango-guard-fired\nmore output\n", True),
        ("", False),
        ("copied 3 files\n", False),  # a copy's own output is not the answer word
        ("copied\ndango-guard-fired\n", False),  # the word counts only on the first line
    ],
)
def test_only_the_word_on_the_first_line_means_fired(stdout: str, fired: bool) -> None:
    from dango.platform.cloud.service_guard import fired_in

    assert fired_in(CommandResult(stdout=stdout, stderr="", exit_code=3)) is fired


def test_a_lost_connection_while_arming_is_a_warning_not_an_error() -> None:
    from dango.platform.cloud.service_guard import ServiceGuard

    ssh: Any = MagicMock()
    ssh.exec_command.side_effect = OSError("connection lost")
    warnings: list[str] = []
    ServiceGuard(ssh, warnings).arm()
    assert len(warnings) == 1


def test_after_disarm_an_event_neither_arms_nor_checks() -> None:
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh(fired=True)
    with _Clock() as clock:
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        callback = guard.watch(None)
        guard.disarm()
        clock.now = 10_000.0
        callback("verify_health", "running")
    assert len(_units(ssh.commands)) == 1
    assert ssh.commands[-1].startswith("systemctl stop ")


def test_disarm_removes_this_runs_marker() -> None:
    from dango.platform.cloud.service_guard import ServiceGuard

    ssh = _Ssh()
    guard = ServiceGuard(ssh, [])
    guard.arm()
    guard.disarm()
    assert ssh.commands[-1].endswith(f"rm -f {guard.marker}")


def test_every_event_checks_for_the_marker_and_stops_when_it_is_there() -> None:
    from dango.platform.cloud.service_guard import (
        ServiceGuard,
        ServiceGuardFiredError,
        fired_check_cmd,
    )

    ssh = _Ssh()
    seen: list[tuple[str, str]] = []
    guard = ServiceGuard(ssh, [])
    guard.arm()
    callback = guard.watch(lambda s, st: seen.append((s, st)))
    callback("restore_files", "running")
    assert ssh.commands[-1] == fired_check_cmd(guard.marker)
    ssh.fired = True
    with pytest.raises(ServiceGuardFiredError) as caught:
        callback("restore_files", "done")
    assert seen == [("restore_files", "running")], "the stopped event must not be passed on"
    assert "dango remote status" in str(caught.value)


def test_a_caught_stop_does_not_let_the_next_checkpoint_pass() -> None:
    from dango.platform.cloud.service_guard import ServiceGuard, ServiceGuardFiredError

    guard = ServiceGuard(_Ssh(fired=True), [])
    guard.arm()
    for _ in range(2):
        with pytest.raises(ServiceGuardFiredError):
            guard.checkpoint()


def test_a_checkpoint_rearms_before_it_checks_for_the_marker() -> None:
    """Stopping the old unit first means a guard in its quiet minute can no longer fire."""
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    with _Clock() as clock:
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        (first,) = _units(ssh.commands)
        clock.now = sg.REARM_INTERVAL + 1
        guard.checkpoint()
    stop_old = next(i for i, c in enumerate(ssh.commands) if f"'{first}.service'" in c)
    check = next(i for i, c in enumerate(ssh.commands) if c.startswith("if [ -e "))
    assert stop_old < check


def test_from_the_clients_own_start_on_nothing_is_checked() -> None:
    from dango.platform.cloud.service_guard import ServiceGuard

    ssh = _Ssh(fired=True)
    guard = ServiceGuard(ssh, [])
    guard.arm()
    callback = guard.watch(None)
    callback("start_services", "running")
    callback("start_services", "done")
    callback("verify_health", "running")
    assert not any(c.startswith("if [ -e ") for c in ssh.commands)
