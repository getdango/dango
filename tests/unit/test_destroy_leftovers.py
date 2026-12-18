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
    # never every process of the uid on the host: other containers can run under the same number
    assert "pkill" not in REMOVE_LEFTOVERS_CMD
    assert "--no-block dango-backup.service" in REMOVE_LEFTOVERS_CMD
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


def test_a_kept_account_is_reported(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path, helper=True)
    server.stack()
    server.leftovers_stdout = "dango-run was not created by Dango and was kept\n"
    result, cloud_yml = run_destroy(server, tmp_path)

    assert result.exit_code == 0, result.output
    assert not cloud_yml.exists()
    assert "Note: dango-run was not created by Dango and was kept" in _flat(result.output)


def test_a_failed_teardown_leaves_the_leftovers_for_the_retry(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path, helper=True)
    server.stack()
    server.set_docker(down_rc=17)
    result, _ = run_destroy(server, tmp_path)

    assert result.exit_code != 0
    assert "leftovers" not in server.events


# --- the script itself, run against a temporary tree with fake system tools ----------------------
#
# The fake user database: ``<root>/db`` (what ``getent`` sees: ``/etc/passwd`` plus, for example,
# LDAP) and ``<root>/etc/passwd`` (the local file). ``<root>/procs`` lists ``pid user``, and
# ``<root>/proc/<pid>/ns/{pid,user}`` say which namespaces each process is in.

_FAKE_TOOL = r"""
import os, sys
root = os.environ["FAKE_ROOT"]
name = sys.argv[1]
args = sys.argv[2:]
with open(os.path.join(root, "calls.log"), "a") as log:
    log.write(" ".join([name, *args]) + "\n")

def rows(path):
    return [r.split(":") for r in open(path).read().splitlines() if r]

def write(path, rs):
    open(path, "w").write("".join(":".join(r) + "\n" for r in rs))

db, local, procs = (os.path.join(root, f) for f in ("db", "etc/passwd", "procs"))
entry = {r[0]: r for r in rows(db)}
if name == "id":
    if args[-1] not in entry:
        sys.exit(1)
    print(entry[args[-1]][2])
elif name == "getent":
    if args[-1] not in entry:
        sys.exit(2)
    print(":".join(entry[args[-1]]))
elif name == "pgrep":
    found = [l.split()[0] for l in open(procs).read().splitlines() if l.split()[1] == args[-1]]
    print("\n".join(found)) if found else sys.exit(1)
elif name == "kill":
    gone = set(args[1:])
    keep = [l for l in open(procs).read().splitlines() if l.split()[0] not in gone]
    open(procs, "w").write("".join(l + "\n" for l in keep))
elif name == "userdel":
    user = args[-1]
    if user not in entry:
        sys.exit(6)
    busy = [l for l in open(procs).read().splitlines() if l.split()[1] == user and l.split()[2] == "host"]
    if busy or os.path.exists(os.path.join(root, "userdel_fails")):
        sys.stderr.write("userdel: user is currently used by process\n")
        sys.exit(8)
    write(db, [r for r in rows(db) if r[0] != user])
    write(local, [r for r in rows(local) if r[0] != user])
sys.exit(0)
"""

_HOST_PID, _HOST_USER = "pid:[4026531836]", "user:[4026531837]"
_RUN = "dango-run:x:1002:1002::/srv/dango/runner/scripts:/usr/sbin/nologin"
_NB = "dango-nb:x:1003:1003::/srv/dango/runner/nb-home:/usr/sbin/nologin"


def _sandbox(
    tmp_path: Path, *, local: list[str], ldap: tuple[str, ...] = ()
) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "sys"
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    tool = root / "fake_tool.py"
    tool.write_text(_FAKE_TOOL, encoding="utf-8")
    for name in ("systemctl", "nft", "id", "getent", "userdel", "pgrep", "kill", "sleep"):
        shim = bin_dir / name
        shim.write_text(
            f"#!/bin/sh\nexec '{sys.executable}' -I '{tool}' {name} \"$@\"\n", encoding="utf-8"
        )
        shim.chmod(0o755)
    for name in ("rm", "sh", "env", "grep", "cut", "readlink"):
        found = subprocess.run(
            ["sh", "-c", f"command -v {name}"], capture_output=True, text=True, check=True
        ).stdout.strip()
        os.symlink(found, bin_dir / name)
    (root / "etc").mkdir()
    rows = ["dango:x:1001:1001::/home/dango:/bin/bash", *local]
    (root / "etc" / "passwd").write_text("".join(r + "\n" for r in rows), encoding="utf-8")
    (root / "db").write_text("".join(r + "\n" for r in [*rows, *ldap]), encoding="utf-8")
    (root / "procs").write_text("", encoding="utf-8")
    _ns(root, "self", _HOST_PID, _HOST_USER)
    env = {"PATH": str(bin_dir), "FAKE_ROOT": str(root)}
    return root, env


def _ns(root: Path, pid: str, pid_ns: str, user_ns: str) -> None:
    ns = root / "proc" / pid / "ns"
    ns.mkdir(parents=True)
    os.symlink(pid_ns, ns / "pid")
    os.symlink(user_ns, ns / "user")


def _process(root: Path, pid: int, user: str, *, pid_ns: str, user_ns: str) -> None:
    """A process of *user*; ``host`` in procs marks one userdel would wait for."""
    _ns(root, str(pid), pid_ns, user_ns)
    where = "host" if pid_ns == _HOST_PID else "elsewhere"
    with (root / "procs").open("a", encoding="utf-8") as f:
        f.write(f"{pid} {user} {where}\n")


def _script_for(root: Path) -> str:
    from dango.platform.cloud.destroy_leftovers import REMOVE_LEFTOVERS_CMD

    script = REMOVE_LEFTOVERS_CMD.replace("/usr/sbin/nft", "nft")
    for prefix in ("/etc/", "/usr/local/sbin/", "/run/", "/proc/"):
        script = script.replace(prefix, f"{root}{prefix}")
    for prefix in ("/etc/", "/usr/local/", "/run/", "/proc/"):  # nothing outside is touched
        assert script.count(prefix) == script.count(f"{root}{prefix}"), prefix
    return script


def _plant(root: Path) -> None:
    for path in _LEFTOVER_PATHS:
        target = Path(f"{root}{path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
    (root / "run" / "dango-compose").mkdir(parents=True)
    (root / "run" / "dango-compose" / "lock").write_text("", encoding="utf-8")


def _mask(root: Path, uid: int) -> Path:
    link = root / "etc" / "systemd" / "system" / f"user@{uid}.service"
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink("/dev/null", link)
    return link


def _run(root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [f"{root}/bin/sh", "-c", _script_for(root)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _users(root: Path) -> list[str]:
    return [r.split(":")[0] for r in (root / "db").read_text(encoding="utf-8").splitlines()]


def _calls(root: Path) -> str:
    return (root / "calls.log").read_text(encoding="utf-8")


def test_the_script_removes_everything_and_can_run_again(tmp_path: Path) -> None:
    root, env = _sandbox(tmp_path, local=[_RUN, _NB])
    _plant(root)
    masks = [_mask(root, 1002), _mask(root, 1003)]
    other_mask = _mask(root, 1500)

    first = _run(root, env)
    assert first.returncode == 0, first.stderr
    assert first.stdout == ""
    for path in _LEFTOVER_PATHS:
        assert not Path(f"{root}{path}").exists(), path
    assert not (root / "run" / "dango-compose").exists()
    # the service user was removed earlier, by destroy's own step 4
    assert _users(root) == ["dango"]
    # the freed uids lose the mask setup put on them; another uid's mask stays
    assert not any(os.path.lexists(m) for m in masks)
    assert os.path.lexists(other_mask)
    calls = _calls(root)
    assert "systemctl disable --now dango-backup.timer" in calls
    assert "systemctl stop --no-block dango-backup.service" in calls
    assert "nft delete table inet dango_runner" in calls

    again = _run(root, env)
    assert again.returncode == 0, again.stderr


def test_the_users_go_before_their_network_rules(tmp_path: Path) -> None:
    root, env = _sandbox(tmp_path, local=[_RUN, _NB])
    assert _run(root, env).returncode == 0
    calls = _calls(root).splitlines()
    last_userdel = max(i for i, c in enumerate(calls) if c.startswith("userdel"))
    assert last_userdel < calls.index("nft delete table inet dango_runner")
    assert last_userdel < calls.index("systemctl disable --now dango-runner-net.service")


def test_only_this_namespace_and_runner_made_namespaces_are_killed(tmp_path: Path) -> None:
    root, env = _sandbox(tmp_path, local=[_RUN, _NB])
    _process(root, 101, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER)
    # a container under the same uid number: own PID namespace, host user namespace
    _process(root, 102, "dango-run", pid_ns="pid:[4026532001]", user_ns=_HOST_USER)
    # a namespace the runner made itself (unprivileged: it needs its own user namespace)
    _process(root, 103, "dango-nb", pid_ns="pid:[4026532002]", user_ns="user:[4026532003]")

    done = _run(root, env)
    assert done.returncode == 0, done.stderr
    kills = [c for c in _calls(root).splitlines() if c.startswith("kill")]
    assert kills == ["kill -KILL 101", "kill -KILL 103"]
    assert (root / "procs").read_text(encoding="utf-8").split() == ["102", "dango-run", "elsewhere"]
    assert _users(root) == ["dango"]


def test_an_account_dango_did_not_create_is_kept_and_not_killed(tmp_path: Path) -> None:
    operator = "dango-run:x:1002:1002::/home/dango-run:/bin/bash"
    root, env = _sandbox(tmp_path, local=[operator, _NB])
    _process(root, 201, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER)
    mask = _mask(root, 1002)

    done = _run(root, env)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "dango-run was not created by Dango and was kept\n"
    assert _users(root) == ["dango", "dango-run"]
    assert "201" in (root / "procs").read_text(encoding="utf-8")
    assert not any(c.startswith(("kill", "userdel dango-run")) for c in _calls(root).splitlines())
    assert os.path.lexists(mask)


@pytest.mark.parametrize(
    "entry",
    [
        # adopted by setup (nologin) but with its own home
        "dango-run:x:1002:1002::/var/lib/dango-run:/usr/sbin/nologin",
        # Dango's home but a login shell
        "dango-run:x:1002:1002::/srv/dango/runner/scripts:/bin/sh",
    ],
)
def test_an_account_that_does_not_match_setup_is_kept(tmp_path: Path, entry: str) -> None:
    root, env = _sandbox(tmp_path, local=[entry, _NB])
    done = _run(root, env)
    assert done.returncode == 0, done.stderr
    assert "dango-run was not created by Dango and was kept" in done.stdout
    assert _users(root) == ["dango", "dango-run"]


def test_an_account_from_the_directory_service_is_kept(tmp_path: Path) -> None:
    root, env = _sandbox(tmp_path, local=[_RUN], ldap=(_NB,))
    done = _run(root, env)
    assert done.returncode == 0, done.stderr
    assert done.stdout == "dango-nb was not created by Dango and was kept\n"
    assert _users(root) == ["dango", "dango-nb"]


def test_the_script_fails_when_a_user_cannot_be_removed(tmp_path: Path) -> None:
    root, env = _sandbox(tmp_path, local=[_RUN, _NB])
    _plant(root)
    (root / "userdel_fails").write_text("", encoding="utf-8")

    done = _run(root, env)
    assert done.returncode == 1
    assert "currently used by process" in done.stderr
    # stopped before the files: a retry finds the users and the rules again
    assert Path(f"{root}/etc/sudoers.d/dango-runner").exists()
