"""tests/factories/destroy_server.py

A temporary server tree and a fake ``docker`` for running ``deploy destroy``'s shell commands.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from click.testing import CliRunner, Result

from dango.cli.commands.deploy import deploy
from dango.platform.cloud import restore_rename
from dango.platform.cloud.ssh import CommandResult
from tests.factories.root_compose_fakes import is_marker_probe, split_wrapper

#: The compose project the server's project.yml names.
PROJECT = "dango-ab12cd34"
#: Another deployment's compose project: destroy must neither report nor touch it.
OTHER = "dango-99999999"

# Behaves as Docker 28 / Compose 2.40 did on a real throwaway project: ``down --volumes``
# exits 0 and keeps a volume that is still in use; a stopped daemon fails every call.
_FAKE_DOCKER = r"""
import json, os, sys

path = os.environ["FAKE_DOCKER_STATE"]
state = json.load(open(path))
args = sys.argv[1:]
state["calls"].append(args)
json.dump(state, open(path, "w"))


def fail(code, text):
    sys.stderr.write(text + "\n")
    sys.exit(code)


if not state["daemon"]:
    fail(1, "Cannot connect to the Docker daemon. Is the docker daemon running?")


def wanted():
    return args[args.index("--filter") + 1].removeprefix("label=com.docker.compose.project=")


if args[0] == "compose":
    project = args[args.index("-p") + 1] if "-p" in args else os.environ["COMPOSE_PROJECT_NAME"]
    assert "down" in args, args
    if state["down_rc"]:
        fail(state["down_rc"], "failed to remove container: device or resource busy")
    state["containers"] = {k: v for k, v in state["containers"].items() if v[0] != project}
    if "--volumes" in args:
        state["volumes"] = {
            k: v for k, v in state["volumes"].items() if v != project or k in state["held"]
        }
    json.dump(state, open(path, "w"))
elif args[0] == "ps":
    for name, (project, running) in state["containers"].items():
        if project == wanted() and (running or "-a" in args):
            print(name)
elif args[:2] == ["volume", "ls"]:
    if state["volume_ls_rc"]:
        fail(state["volume_ls_rc"], "volume ls failed")
    print("".join(f"{k}\n" for k, v in state["volumes"].items() if v == wanted()), end="")
else:
    fail(99, f"unexpected docker call: {args}")
"""


class DestroyServer:
    """A root SSH session whose files live under *tmp_path* and whose Docker is a fake.

    Server paths are rewritten into the temporary tree and the commands run in ``sh`` with a
    ``PATH`` that holds only the fake tools, so the host's Docker can never be reached.
    """

    def __init__(self, tmp_path: Path, *, helper: bool = False) -> None:
        self.root = tmp_path.resolve() / "server"
        self.srv = self.root / "srv" / "dango"
        self.compose = self.srv / "compose"
        self.project = self.srv / "project"
        self.bin = self.root / "bin"
        self.bin.mkdir(parents=True)
        # dash where there is one: it is the ``sh`` of the Ubuntu servers and of CI, and it
        # differs from bash (``command -v`` of a missing program exits 127, not 1).
        for tool, found in (
            ("sh", shutil.which("dash") or shutil.which("sh")),
            ("cat", shutil.which("cat")),
        ):
            assert found
            os.symlink(found, self.bin / tool)
        self.state_file = self.root / "docker.json"
        script = self.root / "fake_docker.py"
        script.write_text(_FAKE_DOCKER, encoding="utf-8")
        shim = self.bin / "docker"
        shim.write_text(
            f"#!/bin/sh\nexec '{sys.executable}' -I '{script}' \"$@\"\n",
            encoding="utf-8",
            newline="\n",
        )
        shim.chmod(0o755)
        self.state_file.write_text(
            json.dumps(
                {
                    "daemon": True,
                    "down_rc": 0,
                    "volume_ls_rc": 0,
                    "held": [],
                    "containers": {},
                    "volumes": {},
                    "calls": [],
                }
            ),
            encoding="utf-8",
        )
        (self.project / ".dango").mkdir(parents=True)
        (self.project / ".dango" / "project.yml").write_text("x", encoding="utf-8")
        (self.project / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        if helper:
            (self.compose / "build").mkdir(parents=True)
            (self.srv / "metabase").mkdir()
            (self.compose / "active").write_text("", encoding="utf-8")
            (self.compose / "project").write_text(f"{PROJECT}\n", encoding="utf-8")
            (self.compose / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        self.commands: list[str] = []
        self.events: list[str] = []
        self.interrupt_rm: list[str] = []
        #: Exit status of the system-leftovers script (destroy_leftovers.REMOVE_LEFTOVERS_CMD)
        self.leftovers_rc = 0
        #: What the system-leftovers script prints (its notes about kept accounts)
        self.leftovers_stdout = ""

    # --- Docker state -----------------------------------------------------------
    def docker(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(self.state_file.read_text(encoding="utf-8"))
        return state

    def set_docker(self, **changes: Any) -> None:
        self.state_file.write_text(json.dumps({**self.docker(), **changes}), encoding="utf-8")

    def stack(self, project: str = PROJECT) -> None:
        """Add this project's containers (one stopped) and volume."""
        state = self.docker()
        state["containers"][f"{project}-metabase-1"] = [project, True]
        state["containers"][f"{project}-dbt-docs-1"] = [project, False]
        state["volumes"][f"{project}_metabase-data"] = project
        self.set_docker(**state)

    def downs(self) -> list[list[str]]:
        return [c for c in self.docker()["calls"] if c[0] == "compose"]

    def uninstall_docker(self) -> None:
        (self.bin / "docker").unlink()

    # --- SSHManager surface -----------------------------------------------------
    def connect(self, _ip: str, **_kw: Any) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def exec_command(self, command: str, timeout: int | None = None, **_kw: Any) -> CommandResult:
        self.commands.append(command)
        if restore_rename.KEPT_MARKER.strip() in command:
            return CommandResult("", "", 0)
        if is_marker_probe(command):
            return CommandResult("", "", 0 if (self.compose / "active").exists() else 1)
        branches = split_wrapper(command)
        if branches is not None:
            if (self.compose / "active").exists():
                return self._helper(branches[0])
            return self._sh(branches[1])
        if "dango-backup.timer" in command and "userdel" in command:
            # never run for real: it removes files under /etc and system users
            self.events.append("leftovers")
            return CommandResult(
                self.leftovers_stdout,
                "userdel failed" if self.leftovers_rc else "",
                self.leftovers_rc,
            )
        if command == "rm -rf /srv/dango":
            self.events.append("srv")
            return self._remove_server_root()
        if command.startswith("if id -u dango"):
            self.events.append("user:dango")
        if command.startswith(("systemctl ", "rm -f ", "if id -u dango")):
            if command.startswith(("systemctl start", "systemctl stop")):
                self.events.append("web:" + command.split()[1])
            return CommandResult("", "", 0)
        return self._sh(command)

    # --- internals --------------------------------------------------------------
    def _sh(self, command: str) -> CommandResult:
        for server_path in ("/srv/dango", "/var/lib/docker"):
            command = command.replace(server_path, f"{self.root}{server_path}")
        done = subprocess.run(
            [str(self.bin / "sh"), "-c", command],
            capture_output=True,
            text=True,
            env={"PATH": str(self.bin), "FAKE_DOCKER_STATE": str(self.state_file)},
            cwd=self.root,
            check=False,
        )
        return CommandResult(done.stdout, done.stderr, done.returncode)

    def _helper(self, helper_cmd: str) -> CommandResult:
        """The helper's ``destroy``: exit 64 unless the files its checks require are there."""
        assert helper_cmd.endswith("dango-compose destroy"), helper_cmd
        self.events.append("helper:destroy")
        needed = ("build", "project", "docker-compose.yml")
        if not all((self.compose / n).exists() for n in needed) or not (
            (self.srv / "metabase").exists()
        ):
            return CommandResult("", "dango-compose: not root-owned", 64)
        name = (self.compose / "project").read_text(encoding="utf-8").strip()
        return self._sh(f"docker compose -p {name} down --volumes --rmi local")

    def _remove_server_root(self) -> CommandResult:
        if self.interrupt_rm:
            # Removes only the named entries, then the connection drops.
            for name in self.interrupt_rm:
                target = self.srv / name
                shutil.rmtree(target) if target.is_dir() else target.unlink()
            self.interrupt_rm = []
            raise OSError("timed out")
        shutil.rmtree(self.srv, ignore_errors=True)
        return CommandResult("", "", 0)

    def removed_server_files(self) -> bool:
        return "rm -rf /srv/dango" in self.commands


def run_destroy(
    server: DestroyServer, tmp_path: Path, *, server_name: str = PROJECT
) -> tuple[Result, Path]:
    """Run ``deploy destroy --force`` for a BYOS project against *server*."""
    cfg = MagicMock(provider="byos", droplet_ip="1.2.3.4", domain=None, ssh_key_path="k")
    (tmp_path / ".dango").mkdir(exist_ok=True)
    cloud_yml = tmp_path / ".dango" / "cloud.yml"
    cloud_yml.write_text("x", encoding="utf-8")
    key = tmp_path / "key"
    key.write_text("k", encoding="utf-8")
    with (
        patch("dango.cli.commands.deploy._load_deploy_config", return_value=(cfg, tmp_path)),
        patch("dango.cli.commands.deploy._resolve_key_path", return_value=key),
        patch("dango.cli.commands.backup_notices.print_secrets_reminder"),
        patch("dango.platform.cloud.ssh.SSHManager", return_value=server),
        patch(
            "dango.platform.cloud.backup.get_remote_compose_project_name",
            return_value=server_name,
        ),
    ):
        result = CliRunner().invoke(deploy, ["destroy", "--force"])
    return result, cloud_yml
