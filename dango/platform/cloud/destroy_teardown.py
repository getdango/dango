"""dango/platform/cloud/destroy_teardown.py

The Docker teardown of ``dango deploy destroy`` on a server of the user's own, and its check.

The teardown counts as finished only when it did not fail and a listing afterwards finds no
container or volume carrying this project's Compose label: ``docker compose down`` also exits 0
when it could not remove a volume that is still in use.  The only command here that removes
anything is that Compose one; everything else only looks.
"""

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from dango.platform.cloud.compose_helper import COMPOSE_DIR, METABASE_DIR, server_compose_cmd
from dango.platform.compose_exec import EXIT_BUSY
from dango.platform.docker import _legacy_path_hash, get_compose_project_name

if TYPE_CHECKING:
    from dango.platform.cloud.ssh import CommandResult, SSHManager

SERVER_PROJECT_DIR = "/srv/dango/project"
#: Where Docker keeps named volumes; read only when the server has no ``docker`` command.
VOLUMES_DIR = "/var/lib/docker/volumes"
#: The names Compose accepts for a project.
_PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_NO_DOCKER = "nodocker"


@dataclass
class Teardown:
    """What the teardown did: *unfinished* is empty only when nothing of the project is left."""

    ran: bool
    unfinished: list[str] = field(default_factory=list)


def run_teardown(ssh: "SSHManager", project_root: Path) -> Teardown:
    """Take down this project's Compose stack and list what is left of it.

    Compose is run only when ``docker`` and the files it needs are on the server; without
    them there is nothing it could do, and the listing alone decides.
    """
    from dango.platform.cloud.backup import (
        get_remote_compose_project_name,
        helper_branch_active,
        root_helper_timeout,
    )

    helper = helper_branch_active(ssh)
    project = get_remote_compose_project_name(ssh, SERVER_PROJECT_DIR)
    names = _project_names(ssh, project_root, project, helper=helper)
    compose_file = f"{COMPOSE_DIR if helper else SERVER_PROJECT_DIR}/docker-compose.yml"
    needed = f"command -v docker >/dev/null 2>&1 && [ -f {compose_file} ]"
    if helper:
        # The helper refuses every run (exit 64) while one of these is missing, as after an
        # interrupted removal of /srv/dango.
        needed += (
            f" && [ -f {COMPOSE_DIR}/project ] && [ -d {COMPOSE_DIR}/build ]"
            f" && [ -d {METABASE_DIR} ]"
        )
    # "|| exit 1": dash exits 127, not 1, for a command -v that finds nothing.
    ran = ssh.exec_command(f"{needed} || exit 1", timeout=30).exit_code != 1

    down = None
    if ran:
        legacy = (
            f"cd {SERVER_PROJECT_DIR} && COMPOSE_PROJECT_NAME={shlex.quote(project)} "
            "docker compose down --volumes --rmi local"
        )
        down = ssh.exec_command(
            server_compose_cmd("destroy", legacy=legacy),
            timeout=root_helper_timeout("destroy") if helper else 120,
        )
    left = ssh.exec_command(_listing_cmd(names), timeout=60)
    return Teardown(ran, _unfinished(down, left, compose_file))


def _project_names(
    ssh: "SSHManager", project_root: Path, server_name: str, *, helper: bool
) -> list[str]:
    """Every name this project's stack may carry on the server; used only to list.

    Compose is run with the name the server uses (the helper's pinned name, else
    *server_name*, read from the server's project.yml).  That file may be unreadable or
    gone, so the local project's name (project.yml is uploaded from here) and the name a
    server project without an id gets are looked for too.
    """
    names = [server_name]
    if helper:
        pinned = ssh.exec_command(f"cat {COMPOSE_DIR}/project 2>/dev/null", timeout=30)
        names.append(pinned.stdout.strip())
    names.append(get_compose_project_name(project_root))
    names.append(f"dango-{_legacy_path_hash(SERVER_PROJECT_DIR)}")
    return [name for name in dict.fromkeys(names) if _PROJECT_NAME.fullmatch(name)]


def _listing_cmd(names: list[str]) -> str:
    """Print ``container|volume PROJECT NAME`` for what is left; non-zero: could not look."""
    return (
        f"for n in {' '.join(shlex.quote(n) for n in names)}; do "
        "if command -v docker >/dev/null 2>&1; then "
        'f="label=com.docker.compose.project=$n"; '
        'c=$(docker ps -a --filter "$f" --format "{{.Names}}") || exit 4; '
        'v=$(docker volume ls -q --filter "$f") || exit 4; '
        f"else echo {_NO_DOCKER}; c=; v=; "
        f'for d in {VOLUMES_DIR}/"$n"_*; do [ ! -e "$d" ] || v="$v ${{d##*/}}"; done; fi; '
        'for x in $c; do echo "container $n $x"; done; '
        'for x in $v; do echo "volume $n $x"; done; done'
    )


def _unfinished(
    down: "CommandResult | None", left: "CommandResult", compose_file: str
) -> list[str]:
    """Why the teardown is not finished and how to finish it (empty: it is)."""
    from dango.platform.cloud.backup import DOCKER_BUSY_MESSAGE

    lines: list[str] = []
    failed = down is not None and down.exit_code != 0
    busy = down is not None and down.exit_code == EXIT_BUSY
    if busy:
        lines.append(DOCKER_BUSY_MESSAGE)
    elif down is not None and failed:
        lines.append(
            f"The Docker teardown failed (exit {down.exit_code}); retry later. "
            f"{_detail(down.stderr)}"
        )
    if left.exit_code != 0:
        lines.append(
            "The server could not be checked for this project's containers and volumes "
            f"(exit {left.exit_code}). {_detail(left.stderr)}"
        )
        lines.append("Make sure Docker is running on the server (systemctl status docker).")
        return lines

    found = [line.split() for line in left.stdout.splitlines()]
    items = [parts for parts in found if len(parts) == 3]
    if items:
        lines.append("These containers and volumes of this project are still on the server:")
        lines.extend(f"  {kind} {_detail(name)}" for kind, _, name in items)
        if [_NO_DOCKER] in found:
            lines.append(
                "Docker is not installed on the server, so they cannot be removed. "
                "Reinstall Docker, then run destroy again."
            )
            return lines
        lines.append(
            "Run destroy again after fixing the cause. Whatever is still listed then must be "
            "removed on the server by hand, after checking that it belongs to this deployment."
        )
        for project in dict.fromkeys(project for kind, project, _ in items if kind == "container"):
            label = f"--filter label=com.docker.compose.project={project}"
            lines.append(f"Containers: docker ps -aq {label} | xargs -r docker rm -f")
        if any(kind == "volume" for kind, _, _ in items):
            lines.append(
                "Volumes: those named above hold this deployment's data (including Metabase). "
                "Remove them only once you no longer need that data, then run destroy again."
            )
    elif failed and not busy:
        lines.append(
            "No containers or volumes of this project were found. If the teardown keeps "
            f"failing, remove {compose_file} on the server and run destroy again."
        )
    return lines


def _detail(text: str) -> str:
    """The end of server output on one line, safe to print on any local console."""
    return " ".join(text.split())[-300:].encode("ascii", "backslashreplace").decode("ascii")
