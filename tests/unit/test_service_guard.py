"""tests/unit/test_service_guard.py

The server-side restart guard: its commands, its wait-then-start script, and its re-arming.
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
    used up every call answers "quiet" (with *always_busy*, every call answers "busy").
    Returns (pgrep calls, systemctl calls).
    """
    from dango.platform.cloud.service_guard import GUARD_SCRIPT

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
        "systemctl": f'echo "systemctl $*" >> "{log}"\n',
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8", newline="\n")
        path.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    subprocess.run(["/bin/sh", "-c", script or GUARD_SCRIPT], env=env, check=True, timeout=60)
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


def test_a_step_seen_again_restarts_the_quiet_count(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import QUIET_POLLS

    pgrep, systemctl = _run_script(tmp_path, ["busy", "quiet", "quiet", "busy"])
    assert systemctl == ["systemctl start dango-web"]
    assert len(pgrep) == 4 + QUIET_POLLS


def test_a_step_that_never_ends_gets_two_hours_then_the_site_starts(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import GUARD_SCRIPT, MAX_POLLS

    assert MAX_POLLS * 15 == 2 * 60 * 60
    cap = f"[ $n -lt {MAX_POLLS} ]"
    assert GUARD_SCRIPT.count(cap) == 1
    # Run with a cap of 40 checks instead of 480 (same loop; keeps the test fast).
    short = GUARD_SCRIPT.replace(cap, "[ $n -lt 40 ]")
    pgrep, systemctl = _run_script(tmp_path, [], always_busy=True, script=short)
    assert len(pgrep) == 40
    assert systemctl == ["systemctl start dango-web"]


def test_the_arm_command_hands_the_script_to_systemd_run_unchanged() -> None:
    from dango.platform.cloud.service_guard import GUARD_SCRIPT, GUARD_WINDOW, arm_command

    argv = shlex.split(arm_command("dango-service-guard-x-1"))
    assert argv[:4] == [
        "systemd-run",
        "--collect",
        "--unit=dango-service-guard-x-1",
        f"--on-active={GUARD_WINDOW}",
    ]
    assert argv[4:] == ["/bin/sh", "-c", GUARD_SCRIPT]
    assert "'" not in GUARD_SCRIPT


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
    from dango.platform.cloud.service_guard import GUARD_SCRIPT

    return [
        f"/bin/sh -c {GUARD_SCRIPT}",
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


# ---- arming, re-arming and disarming over SSH ---------------------------------------------


class _Ssh:
    """Records commands; commands containing a string in *fail* exit 1."""

    def __init__(self, fail: tuple[str, ...] = ()) -> None:
        self.commands: list[str] = []
        self.fail = fail

    def exec_command(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        code = 1 if any(f in command for f in self.fail) else 0
        return CommandResult(stdout="", stderr="", exit_code=code)


def _units(commands: list[str]) -> list[str]:
    return [m.group(1) for c in commands if (m := re.search(r"--unit=(\S+)", c))]


def test_arm_clears_earlier_guards_then_arms_one() -> None:
    from dango.platform.cloud.service_guard import GUARD_PREFIX, ServiceGuard

    ssh = _Ssh()
    ServiceGuard(ssh, []).arm()
    assert f"'{GUARD_PREFIX}-*.timer'" in ssh.commands[0]
    assert ssh.commands[0].startswith("systemctl stop ")
    assert len(_units(ssh.commands)) == 1
    assert _units(ssh.commands)[0].startswith(f"{GUARD_PREFIX}-")


def test_a_completed_step_rearms_new_unit_first_then_stops_the_old_one() -> None:
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    seen: list[tuple[str, str]] = []
    clock = iter([0.0, sg.REARM_INTERVAL + 1, sg.REARM_INTERVAL + 2])
    with patch.object(sg.time, "monotonic", side_effect=lambda: next(clock)):
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        callback = guard.watch(lambda s, st: seen.append((s, st)))
        callback("restore_files", "running")  # not a completed step
        assert len(_units(ssh.commands)) == 1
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
    with patch.object(sg.time, "monotonic", return_value=5.0):
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        callback = guard.watch(None)
        for _ in range(20):
            callback("step", "done")
    assert len(_units(ssh.commands)) == 1


def test_a_failed_rearm_stops_the_old_guard_and_warns() -> None:
    """An old guard that keeps waiting could fire while this live client continues."""
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    warnings: list[str] = []
    clock = iter([0.0, sg.REARM_INTERVAL + 1, sg.REARM_INTERVAL + 2])
    with patch.object(sg.time, "monotonic", side_effect=lambda: next(clock)):
        guard = sg.ServiceGuard(ssh, warnings)
        guard.arm()
        (first,) = _units(ssh.commands)
        ssh.fail = ("systemd-run",)
        guard.watch(None)("restore_files", "done")
    assert any(f"'{first}.service'" in c and c.startswith("systemctl stop") for c in ssh.commands)
    assert len(warnings) == 1 and "dango remote repair" in warnings[0]


def test_a_failed_arm_is_a_warning_not_an_error() -> None:
    from dango.platform.cloud.service_guard import ServiceGuard

    warnings: list[str] = []
    ServiceGuard(_Ssh(fail=("systemd-run",)), warnings).arm()
    assert len(warnings) == 1 and "dango remote repair" in warnings[0]


def test_a_lost_connection_while_arming_is_a_warning_not_an_error() -> None:
    from dango.platform.cloud.service_guard import ServiceGuard

    ssh: Any = MagicMock()
    ssh.exec_command.side_effect = OSError("connection lost")
    warnings: list[str] = []
    ServiceGuard(ssh, warnings).arm()
    assert len(warnings) == 1


def test_after_disarm_a_completed_step_does_not_arm_again() -> None:
    from dango.platform.cloud import service_guard as sg

    ssh = _Ssh()
    clock = iter([0.0, 10_000.0, 20_000.0])
    with patch.object(sg.time, "monotonic", side_effect=lambda: next(clock, 30_000.0)):
        guard = sg.ServiceGuard(ssh, [])
        guard.arm()
        callback = guard.watch(None)
        guard.disarm()
        callback("start_services", "done")
    assert len(_units(ssh.commands)) == 1
    assert ssh.commands[-1].startswith("systemctl stop ")
