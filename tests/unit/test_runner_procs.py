"""tests/unit/test_runner_procs.py

Ending runner processes (setup and upgrade's quiesce, ``runner_procs``) leaves other containers'
processes alone and never acts on an account setup refused.

``pkill -u`` matched every process with the runner's uid in every PID namespace, so a container
running under the same uid number was killed, and a container that restarted it made quiesce
exit 8. Quiesce also ran before setup's user check, so an operator's own ``dango-run`` login
account had its processes killed and its crontab, ``at`` jobs and home units cleared.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from dango.platform.cloud import runner_access_scripts as access
from dango.platform.cloud import runner_persistence as rp
from dango.platform.cloud import runner_procs, runner_scripts

pytestmark = pytest.mark.unit

DASH = shutil.which("dash") or "/bin/sh"
_HOST_PID, _HOST_USER = "pid:[4026531836]", "user:[4026531837]"

_TOOLS = {
    "getent": 'grep "^$2:" "$ROOT/db" || exit 2\n',
    "id": 'grep "^$2:" "$ROOT/db" | cut -d: -f3\n',
    "pgrep": 'out=$(awk -v u="$2" \'$2 == u {print $1}\' "$ROOT/procs"); [ -n "$out" ] || exit 1\n'
    'echo "$out"\n',
    # a process listed as "sticky" survives the signal (a container that restarts it)
    "kill": 'echo "kill $*" >>"$ROOT/calls.log"\nshift\nfor p in "$@"; do\n'
    '  awk -v p="$p" \'$1 != p || $3 == "sticky"\' "$ROOT/procs" >"$ROOT/procs.new"\n'
    '  mv "$ROOT/procs.new" "$ROOT/procs"\ndone\n',
    "crontab": 'echo "crontab $*" >>"$ROOT/calls.log"\n',
    "loginctl": 'echo "loginctl $*" >>"$ROOT/calls.log"\n',
    "systemctl": 'echo "systemctl $*" >>"$ROOT/calls.log"\nexit 3\n',
    "atq": "exit 0\n",
    "atrm": "exit 0\n",
    "sleep": "exit 0\n",
}


class Server:
    """A temp tree with a fake user database, process table and ``/proc`` namespace links.

    *accounts* maps a user to its shell; *homes* overrides the home (default: Dango's home for
    that runner under ``<root>/srv``); a user in *unlisted* is in the user database (``getent``)
    but not in ``<root>/etc/passwd`` (a directory-service account).
    """

    def __init__(
        self,
        root: Path,
        accounts: dict[str, str],
        *,
        homes: dict[str, Path] | None = None,
        unlisted: tuple[str, ...] = (),
    ) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in _TOOLS.items():
            tool = self.bin / name
            tool.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            tool.chmod(0o755)
        self.srv = root / "srv"
        dango_homes = runner_scripts._homes(str(self.srv))
        self.homes: dict[str, Path] = {}
        rows = []
        for i, (user, shell) in enumerate(accounts.items()):
            home = (homes or {}).get(user) or Path(dango_homes[user])
            (home / ".config" / "systemd" / "user").mkdir(parents=True)
            (home / ".ssh").mkdir()
            (home / ".ssh" / "authorized_keys").write_text("key\n", encoding="utf-8")
            self.homes[user] = home
            rows.append(f"{user}:x:{1002 + i}:{1002 + i}::{home}:{shell}")
        (root / "db").write_text("".join(r + "\n" for r in rows), encoding="utf-8")
        (root / "etc").mkdir()
        listed = [r for r in rows if r.split(":")[0] not in unlisted]
        (root / "etc" / "passwd").write_text("".join(r + "\n" for r in listed), encoding="utf-8")
        (root / "procs").write_text("", encoding="utf-8")
        (root / "calls.log").write_text("", encoding="utf-8")
        self.ns("self", _HOST_PID, _HOST_USER)

    def ns(self, pid: str, pid_ns: str, user_ns: str) -> None:
        ns = self.root / "proc" / pid / "ns"
        ns.mkdir(parents=True)
        os.symlink(pid_ns, ns / "pid")
        os.symlink(user_ns, ns / "user")

    def process(
        self,
        pid: int,
        user: str,
        *,
        pid_ns: str | None = None,
        user_ns: str | None = None,
        root_dir: Path | None = None,
        sticky: bool = False,
    ) -> None:
        """A process; without *pid_ns*/*user_ns* its namespace links cannot be read."""
        if pid_ns is not None and user_ns is not None:
            self.ns(str(pid), pid_ns, user_ns)
        if root_dir is not None:
            os.symlink(root_dir, self.root / "proc" / str(pid) / "root")
        with (self.root / "procs").open("a", encoding="utf-8") as f:
            f.write(f"{pid} {user} {'sticky' if sticky else 'normal'}\n")

    def quiesce(self) -> subprocess.CompletedProcess[str]:
        paths = rp.PersistencePaths(
            linger_dir=str(self.root / "linger"),
            cron_spool=str(self.root / "crontabs"),
            at_spool=str(self.root / "atjobs"),
            srv_dir=str(self.srv),
            etc=str(self.root / "etc"),
        )
        script = access.quiesce_script(stop_web=False, paths=paths)
        script = script.replace(f"{runner_procs.PROC}/", f"{self.root}/proc/")
        assert "/proc/" not in script.replace(f"{self.root}/proc/", "")
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "ROOT": str(self.root)}
        return subprocess.run([DASH, "-c", script], capture_output=True, text=True, env=env)

    def calls(self) -> list[str]:
        return (self.root / "calls.log").read_text(encoding="utf-8").splitlines()

    def pids(self) -> list[str]:
        return [line.split()[0] for line in (self.root / "procs").read_text().splitlines()]


_NOLOGIN = "/usr/sbin/nologin"


def test_quiesce_text_has_no_host_wide_kill() -> None:
    text = access.quiesce_script(stop_web=True)
    assert "pkill" not in text
    assert "kill_runner" in text and "/proc/self/ns/pid" in text


def test_a_container_under_the_runner_uid_is_neither_killed_nor_waited_for(
    tmp_path: Path,
) -> None:
    server = Server(tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN})
    server.process(101, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER)
    # a container: its own PID namespace, the host user namespace; it restarts its process
    server.process(102, "dango-run", pid_ns="pid:[4026532001]", user_ns=_HOST_USER, sticky=True)

    done = server.quiesce()
    assert done.returncode == 0, done.stderr
    assert [c for c in server.calls() if c.startswith("kill")] == ["kill -KILL 101"]
    assert server.pids() == ["102"]


def test_a_namespace_the_runner_made_is_still_killed(tmp_path: Path) -> None:
    server = Server(tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN})
    server.process(103, "dango-nb", pid_ns="pid:[4026532002]", user_ns="user:[4026532003]")

    done = server.quiesce()
    assert done.returncode == 0, done.stderr
    assert "kill -KILL 103" in server.calls()
    assert server.pids() == []


def test_a_runner_made_namespace_that_survives_still_fails_quiesce(tmp_path: Path) -> None:
    server = Server(tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN})
    server.process(
        104, "dango-nb", pid_ns="pid:[4026532002]", user_ns="user:[4026532003]", sticky=True
    )

    done = server.quiesce()
    assert done.returncode == 8
    assert "processes of dango-nb are still running" in done.stderr


def test_without_namespace_links_every_process_of_the_runner_is_killed(tmp_path: Path) -> None:
    server = Server(tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN})
    shutil.rmtree(tmp_path / "proc" / "self")
    with (tmp_path / "procs").open("a", encoding="utf-8") as f:
        f.write("105 dango-run normal\n106 dango-run normal\n")

    done = server.quiesce()
    assert done.returncode == 0, done.stderr
    assert "kill -KILL 105 106" in [" ".join(c.split()) for c in server.calls()]


def test_an_account_with_a_login_shell_is_left_alone(tmp_path: Path) -> None:
    # setup refuses this account (users_script exits 5), but quiesce runs before that check
    server = Server(tmp_path, {"dango-run": "/bin/bash", "dango-nb": _NOLOGIN})
    server.process(201, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER)
    server.process(202, "dango-nb", pid_ns=_HOST_PID, user_ns=_HOST_USER)
    operator_units = server.homes["dango-run"] / ".config" / "systemd"

    done = server.quiesce()
    assert done.returncode == 0, done.stderr
    calls = server.calls()
    assert server.pids() == ["201"]
    assert not [c for c in calls if "dango-run" in c]
    assert "crontab -r -u dango-nb" in calls
    assert operator_units.is_dir()
    assert not (server.homes["dango-nb"] / ".config" / "systemd").exists()


def test_a_process_whose_namespace_links_cannot_be_read_is_killed(tmp_path: Path) -> None:
    # fail-closed: this shell reads its own links, the process's cannot be read (ptrace rules)
    server = Server(tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN})
    server.process(107, "dango-run")

    done = server.quiesce()
    assert done.returncode == 0, done.stderr
    assert "kill -KILL 107" in server.calls()
    assert server.pids() == []


def test_a_host_pid_container_under_the_runner_uid_is_spared(tmp_path: Path) -> None:
    # --pid=host: host PID and user namespaces, but its own root directory
    server = Server(tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN})
    image_root = tmp_path / "image-root"
    image_root.mkdir()
    server.process(
        108, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER, root_dir=image_root, sticky=True
    )
    server.process(109, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER, root_dir=Path("/"))

    done = server.quiesce()
    assert done.returncode == 0, done.stderr
    assert [c for c in server.calls() if c.startswith("kill")] == ["kill -KILL 109"]
    assert server.pids() == ["108"]


def test_a_root_that_cannot_be_read_counts_as_a_runner_process(tmp_path: Path) -> None:
    server = Server(tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN})
    server.process(110, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER)
    os.symlink(tmp_path / "missing", tmp_path / "proc" / "110" / "root")

    done = server.quiesce()
    assert done.returncode == 0, done.stderr
    assert "kill -KILL 110" in server.calls()


@pytest.mark.parametrize(
    ("label", "home", "unlisted"),
    [
        ("adopted nologin account with its own home", "operator", ()),
        ("directory-service account with Dango's home", None, ("dango-run",)),
    ],
)
def test_an_account_dango_did_not_create_is_left_alone(
    tmp_path: Path, label: str, home: str | None, unlisted: tuple[str, ...]
) -> None:
    homes = {"dango-run": tmp_path / "home" / "dango-run"} if home else None
    server = Server(
        tmp_path, {"dango-run": _NOLOGIN, "dango-nb": _NOLOGIN}, homes=homes, unlisted=unlisted
    )
    server.process(301, "dango-run", pid_ns=_HOST_PID, user_ns=_HOST_USER)
    keep = server.homes["dango-run"]

    done = server.quiesce()
    assert done.returncode == 0, (label, done.stderr)
    assert server.pids() == ["301"], label
    assert not [c for c in server.calls() if "dango-run" in c], label
    assert (keep / ".ssh" / "authorized_keys").is_file(), label
    assert (keep / ".config" / "systemd" / "user").is_dir(), label
    assert not (server.homes["dango-nb"] / ".ssh").exists()
