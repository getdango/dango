"""dango/platform/cloud/metabase_volume.py

Remove a server's Metabase volume for ``remote reset-metabase`` and prove it is gone.

``docker compose down --volumes`` exits 0 even when it keeps a volume that another
container uses, and the legacy command also ends in ``|| true``, so neither exit status
says the volume was removed.  Only a ``docker volume inspect`` answering that there is no
such volume does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dango.exceptions import CloudSSHError
from dango.platform.cloud.backup import (
    DOCKER_BUSY_MESSAGE,
    helper_branch_active,
    root_helper_timeout,
)
from dango.platform.cloud.compose_helper import server_compose_cmd
from dango.platform.compose_exec import EXIT_BUSY

if TYPE_CHECKING:
    from dango.platform.cloud.ssh import SSHManager


def remove_metabase_volume(
    ssh: SSHManager, project_dir: str, compose_name: str, project_id: str
) -> str | None:
    """Remove the Metabase container and volume.

    Args:
        ssh: Connected root session.
        project_dir: The server's project directory.
        compose_name: Compose project name used for the removal.
        project_id: The server's validated (hex) project id.  The volume looked for is
            named from it, so a compose name that does not match cannot pass for proof.

    Returns:
        ``None`` once the volume is proven absent, else a sentence saying why it is not.
        On a helper server the helper inspects the volume of its own pinned name.
    """
    volume = f"dango-{project_id[:8]}_metabase-data"
    unverified = f"Could not verify that the Metabase volume {volume} was removed."
    try:
        down = server_compose_cmd(
            "down-volumes",
            "metabase",
            legacy=(
                f"cd {project_dir} && "
                f"COMPOSE_PROJECT_NAME={compose_name} docker compose down metabase --volumes "
                "2>/dev/null || true"
            ),
        )
        helper_on = helper_branch_active(ssh)
        removed = ssh.exec_command(
            down, timeout=root_helper_timeout("down-volumes") if helper_on else 60
        )
        if removed.exit_code == EXIT_BUSY:
            return DOCKER_BUSY_MESSAGE
        if removed.exit_code != 0:
            return (
                f"The Metabase volume {volume} could not be removed (exit {removed.exit_code}); "
                "retry later."
            )
        check = ssh.exec_command(
            server_compose_cmd(
                "volume-path",
                legacy=f"docker volume inspect {volume} --format '{{{{.Mountpoint}}}}'",
            ),
            timeout=root_helper_timeout("volume-path") if helper_on else None,
        )
    except CloudSSHError:
        return f"{unverified} The connection to the server failed."
    if check.exit_code == 0:
        return (
            f"The Metabase volume {volume} is still on the server. Another container may be "
            f"using it (see: docker ps -a --filter volume={volume})."
        )
    # Any other failure (daemon down, helper refusal, timeout) proves nothing.
    if "no such volume" not in check.stderr.lower():
        return unverified
    return None
