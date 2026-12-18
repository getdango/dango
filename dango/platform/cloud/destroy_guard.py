"""dango/platform/cloud/destroy_guard.py

The mount checks ``dango deploy destroy`` makes before it deletes a directory on a server.

Destroy deletes two trees on a server of the user's own: ``/srv/dango`` (``rm -rf``) and the
``dango`` user's home (``userdel -r``).  Both go through a mount below them and delete what
is mounted there, so each is checked with the restore cleanup's mount-table check
(:mod:`dango.platform.cloud.restore_rename`): a mount at or below the directory, a mount
table that cannot be read or parsed, or a check that cannot run, means nothing is deleted.
"""

from typing import TYPE_CHECKING

from dango.platform.cloud.restore_rename import KEPT_MARKER, leftover_check_cmd

if TYPE_CHECKING:
    from dango.platform.cloud.ssh import SSHManager

SERVER_ROOT = "/srv/dango"
REMOVE_SERVER_ROOT_CMD = f"rm -rf {SERVER_ROOT}"
#: Succeeds without doing anything when there is no ``dango`` user (a repeated destroy).
REMOVE_USER_CMD = "if id -u dango >/dev/null 2>&1; then userdel -r dango; fi"


def server_root_refusal(ssh: "SSHManager") -> "str | None":
    """Why :data:`SERVER_ROOT` must not be deleted, or None if it may."""
    return _refusal(ssh, SERVER_ROOT, leftover_check_cmd(SERVER_ROOT))


def home_refusal(ssh: "SSHManager") -> "str | None":
    """Why the ``dango`` user and its home must not be removed, or None if they may be.

    The home is the one in the server's user database, which is what ``userdel -r`` deletes.
    """
    command = (
        "if id -u dango >/dev/null 2>&1; then h=$(getent passwd dango | cut -d: -f6); "
        '[ -n "$h" ] || { echo "its home directory cannot be looked up" >&2; exit 1; }; '
        f"{leftover_check_cmd(chr(34) + '$h' + chr(34))}; fi"
    )
    return _refusal(ssh, "the home directory of the dango user", command)


def mount_refusals(ssh: "SSHManager") -> list[str]:
    """Every reason destroy must not delete a server directory (empty: it may)."""
    return [reason for reason in (server_root_refusal(ssh), home_refusal(ssh)) if reason]


def _refusal(ssh: "SSHManager", label: str, command: str) -> "str | None":
    result = ssh.exec_command(command)
    if result.exit_code == 0:
        return None
    for line in result.stderr.splitlines():
        if line.startswith(KEPT_MARKER):
            return _ascii(line[len(KEPT_MARKER) :])
    detail = " ".join(result.stderr.split())[:300]
    return _ascii(f"{label} could not be checked for mounts (exit {result.exit_code}) {detail}")


def _ascii(text: str) -> str:
    """Server text made safe to print on any local console."""
    return text.encode("ascii", "backslashreplace").decode("ascii")
