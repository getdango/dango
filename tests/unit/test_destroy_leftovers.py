"""tests/unit/test_destroy_leftovers.py

``dango deploy destroy`` (BYOS) removes what server setup installed outside ``/srv/dango``: the
backup timer and service, the sudoers rules, the root compose helper, the runner users and their
network rules.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.factories.destroy_server import DestroyServer, run_destroy

pytestmark = pytest.mark.unit

_LEFTOVER_PATHS = [
    "/etc/systemd/system/dango-backup.service",
    "/etc/systemd/system/dango-backup.timer",
    "/etc/sudoers.d/dango-runner",
    "/etc/sudoers.d/dango-compose",
    "/usr/local/sbin/dango-compose",
    "/etc/nftables.d/dango-runner.nft",
    "/etc/systemd/system/dango-runner-net.service",
]


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_destroy_removes_the_system_leftovers_after_the_teardown(tmp_path: Path) -> None:
    from dango.platform.cloud.destroy_leftovers import REMOVE_LEFTOVERS_CMD

    server = DestroyServer(tmp_path, helper=True)
    server.stack()
    result, cloud_yml = run_destroy(server, tmp_path)

    assert result.exit_code == 0, result.output
    assert not cloud_yml.exists()
    assert REMOVE_LEFTOVERS_CMD in server.commands
    events = server.events
    # after the Docker teardown and the deletes of /srv/dango and the dango user
    assert events.index("helper:destroy") < events.index("srv")
    assert events.index("srv") < events.index("user:dango") < events.index("leftovers")


def test_the_script_names_every_leftover() -> None:
    from dango.platform.cloud.destroy_leftovers import REMOVE_LEFTOVERS_CMD

    for path in _LEFTOVER_PATHS:
        assert path in REMOVE_LEFTOVERS_CMD
    for user in ("dango-run", "dango-nb"):
        assert f"userdel {user}" in REMOVE_LEFTOVERS_CMD
    assert "dango-backup.timer" in REMOVE_LEFTOVERS_CMD
    assert "delete table inet dango_runner" in REMOVE_LEFTOVERS_CMD
    assert "/run/dango-compose" in REMOVE_LEFTOVERS_CMD


def test_a_failed_leftover_removal_stops_the_destroy(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path, helper=True)
    server.stack()
    server.leftovers_rc = 1
    result, cloud_yml = run_destroy(server, tmp_path)

    out = _flat(result.output)
    assert result.exit_code != 0, out
    assert cloud_yml.exists()
    assert "runner users" in out and "userdel failed" in out
    assert not any("Caddyfile" in c for c in server.commands)


def test_a_failed_teardown_leaves_the_leftovers_for_the_retry(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path, helper=True)
    server.stack()
    server.set_docker(down_rc=17)
    result, _ = run_destroy(server, tmp_path)

    assert result.exit_code != 0
    assert "leftovers" not in server.events


# --- the script itself, run against a temporary tree with fake system tools ----------------------

_FAKE_TOOL = r"""
import os, sys
root = os.environ["FAKE_ROOT"]
name = sys.argv[1]
args = sys.argv[2:]
with open(os.path.join(root, "calls.log"), "a") as log:
    log.write(" ".join([name, *args]) + "\n")
users_file = os.path.join(root, "users")
users = open(users_file).read().split()
if name == "id":
    sys.exit(0 if args[-1] in users else 1)
if name == "userdel":
    if args[-1] not in users:
        sys.exit(6)
    if os.path.exists(os.path.join(root, "userdel_fails")):
        sys.stderr.write("userdel: user is currently used by process\n")
        sys.exit(8)
    open(users_file, "w").write(" ".join(u for u in users if u != args[-1]))
sys.exit(0)
"""


def _sandbox(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "sys"
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    tool = root / "fake_tool.py"
    tool.write_text(_FAKE_TOOL, encoding="utf-8")
    for name in ("systemctl", "nft", "id", "userdel", "pkill", "sleep"):
        shim = bin_dir / name
        shim.write_text(
            f"#!/bin/sh\nexec '{sys.executable}' -I '{tool}' {name} \"$@\"\n", encoding="utf-8"
        )
        shim.chmod(0o755)
    for name in ("rm", "sh"):
        found = subprocess.run(
            ["sh", "-c", f"command -v {name}"], capture_output=True, text=True, check=True
        ).stdout.strip()
        os.symlink(found, bin_dir / name)
    (root / "users").write_text("dango dango-run dango-nb", encoding="utf-8")
    env = {"PATH": str(bin_dir), "FAKE_ROOT": str(root)}
    return root, env


def _script_for(root: Path) -> str:
    from dango.platform.cloud.destroy_leftovers import REMOVE_LEFTOVERS_CMD

    script = REMOVE_LEFTOVERS_CMD.replace("/usr/sbin/nft", "nft")
    for prefix in ("/etc/", "/usr/local/sbin/", "/run/"):
        script = script.replace(prefix, f"{root}{prefix}")
    for prefix in ("/etc/", "/usr/", "/run/"):  # nothing outside the sandbox is touched
        assert script.count(prefix) == script.count(f"{root}{prefix}"), prefix
    return script


def _plant(root: Path) -> None:
    for path in _LEFTOVER_PATHS:
        target = Path(f"{root}{path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
    (root / "run" / "dango-compose").mkdir(parents=True)
    (root / "run" / "dango-compose" / "lock").write_text("", encoding="utf-8")


def test_the_script_removes_everything_and_can_run_again(tmp_path: Path) -> None:
    root, env = _sandbox(tmp_path)
    _plant(root)
    script = _script_for(root)

    first = subprocess.run(
        [f"{root}/bin/sh", "-c", script], env=env, capture_output=True, text=True, check=False
    )
    assert first.returncode == 0, first.stderr
    for path in _LEFTOVER_PATHS:
        assert not Path(f"{root}{path}").exists(), path
    assert not (root / "run" / "dango-compose").exists()
    # the service user is removed later by destroy's own step, with its home
    assert (root / "users").read_text(encoding="utf-8").split() == ["dango"]
    calls = (root / "calls.log").read_text(encoding="utf-8")
    assert "systemctl disable --now dango-backup.timer" in calls
    assert "nft delete table inet dango_runner" in calls
    assert "pkill -KILL -u dango-run" in calls

    again = subprocess.run(
        [f"{root}/bin/sh", "-c", script], env=env, capture_output=True, text=True, check=False
    )
    assert again.returncode == 0, again.stderr


def test_the_script_fails_when_a_user_cannot_be_removed(tmp_path: Path) -> None:
    root, env = _sandbox(tmp_path)
    _plant(root)
    (root / "userdel_fails").write_text("", encoding="utf-8")

    done = subprocess.run(
        [f"{root}/bin/sh", "-c", _script_for(root)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1
    assert "currently used by process" in done.stderr
