"""dango/platform/cloud/destroy_leftovers.py

The system-wide pieces ``dango deploy destroy`` (BYOS) removes from a server besides
``/srv/dango``, the ``dango-web`` unit and the ``dango`` user.

Server setup also installs, outside ``/srv/dango``: the scheduled backup's ``dango-backup``
service and timer, two sudoers rules (``dango-runner``: the ``dango`` user runs scripts as the
runner users; ``dango-compose``: the ``dango`` user runs the root compose helper), the root
compose helper itself and its lock directory, the runner network rules (an nftables table, its
rules file and the unit that loads it), and the two runner users ``dango-run`` and ``dango-nb``
(no home of their own: their directories are under ``/srv/dango``). Left behind, a sudoers rule
would keep granting root commands to whoever is later given one of those user names, and the
backup timer would keep starting.

One root shell script removes them all. Every step is idempotent, so a repeated destroy (or one
on a server set up by an older version that has none of these) succeeds. The script stops with
exit 1 at the first removal that fails; services, the nftables table and daemon-reload are best
effort. Not removed (harmless, kept on purpose): ``/etc/logrotate.d/dango``, the journald drop-in,
``/opt/dango/python`` and the SSH and firewall hardening.

Server-only code: the script runs on the Ubuntu server over SSH, as root.
"""

from __future__ import annotations

from dango.platform.cloud import compose_helper, runner_scripts

BACKUP_UNITS = (
    "/etc/systemd/system/dango-backup.service",
    "/etc/systemd/system/dango-backup.timer",
)
#: Files removed with ``rm -f``.
FILES = (
    *BACKUP_UNITS,
    runner_scripts.SUDOERS_PATH,
    compose_helper.SUDOERS_PATH,
    compose_helper.HELPER_PATH,
    runner_scripts.NFT_PATH,
    runner_scripts.UNIT_PATH,
)
DIRECTORIES = (compose_helper.LOCK_DIR,)
USERS = runner_scripts.RUNNER_USERS


def remove_leftovers_cmd() -> str:
    """The root shell script that removes the pieces listed in this module's docstring."""
    q = runner_scripts.q
    lines = [
        "systemctl disable --now dango-backup.timer >/dev/null 2>&1 || true",
        "systemctl stop dango-backup.service >/dev/null 2>&1 || true",
        f"systemctl disable --now {runner_scripts.UNIT_NAME} >/dev/null 2>&1 || true",
        f"{runner_scripts.NFT_BIN} delete table inet {runner_scripts.NFT_TABLE}"
        " >/dev/null 2>&1 || true",
        f"rm -f {' '.join(q(p) for p in FILES)} || exit 1",
        f"rm -rf {' '.join(q(p) for p in DIRECTORIES)} || exit 1",
        "systemctl daemon-reload >/dev/null 2>&1 || true",
    ]
    for user in USERS:
        # a process of the user (a script still running) makes userdel refuse
        lines.append(
            f"if id -u {q(user)} >/dev/null 2>&1; then"
            f" pkill -KILL -u {q(user)} >/dev/null 2>&1;"
            f" userdel {q(user)} || {{ sleep 1; userdel {q(user)}; }} || exit 1; fi"
        )
    return "\n".join(lines) + "\n"


REMOVE_LEFTOVERS_CMD = remove_leftovers_cmd()
