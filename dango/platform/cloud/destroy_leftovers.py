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

One root shell script removes them all, in this order: the backup timer (a running backup is
not waited for: it works on the deleted ``/srv/dango``), then the runner users, then their network
rules (so no runner process is left running without them), then the files.

A runner user is deleted only when its account is the one setup creates: listed in
``/etc/passwd`` with Dango's home for it (``/srv/dango/runner/scripts`` or ``.../nb-home``, the
same since 1.0.14) and the ``nologin`` shell. An account of that name that setup adopted or refused
(an operator's own, one from LDAP) is kept, nothing of it is killed, and the script prints
``<user> was not created by Dango and was kept``. Before deleting a runner, the script removes the
``user@<uid>.service`` mask setup put on its uid (a link to ``/dev/null``), since the uid is free
afterwards and the next account to get it would have no systemd user manager. Only the runner's
processes in this PID namespace or in a user namespace of their own are killed
(``runner_procs``), never another container's that runs under the same uid number.

Every step is idempotent, so a repeated destroy (or one on a server set up by an older version
that has none of these) succeeds. The script stops with exit 1 at the first removal that fails
(a file, the mask, ``userdel``); services, the nftables table and daemon-reload are best effort.

Not removed (harmless, kept on purpose): ``/etc/logrotate.d/dango``, the journald drop-in,
``/opt/dango/python``, the server-wide SSH and firewall hardening, and these runner entries,
which only deny and are keyed by name: ``/etc/ssh/sshd_config.d/dango-runner.conf``
(``DenyUsers``), the runner names in ``/etc/cron.deny`` and ``/etc/at.deny``, and the
``u:dango-nb:---`` ACL on the target of a project ``data`` link outside ``/srv/dango``.

Server-only code: the script runs on the Ubuntu server over SSH, as root.
"""

from __future__ import annotations

from dango.platform.cloud import compose_helper, runner_procs, runner_scripts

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


#: Home setup gives each runner user (``runner_scripts.users_script``).
HOMES = runner_scripts._homes(runner_scripts.SRV_DIR)
#: Where ``systemctl mask user@<uid>.service`` puts its link (``runner_persistence``).
USER_UNIT_DIR = "/etc/systemd/system"


def _remove_user(user: str, home: str) -> str:
    """Shell block: delete *user* if setup created it, else keep it and say so."""
    u = runner_scripts.q(user)
    entry = f"getent passwd {u} 2>/dev/null"
    mask = f'"{USER_UNIT_DIR}/user@$uid.service"'
    return "\n".join(
        [
            f"if id -u {u} >/dev/null 2>&1; then",
            f"  if grep -q '^{user}:' /etc/passwd"
            f' && [ "$({entry} | cut -d: -f6)" = {runner_scripts.q(home)} ]'
            f' && [ "$({entry} | cut -d: -f7)" = {runner_scripts.NOLOGIN} ]; then',
            f"    uid=$(id -u {u}) || exit 1",
            f'    if [ -L {mask} ] && [ "$(readlink {mask})" = /dev/null ]; then',
            f"      rm -f {mask} || exit 1",
            "    fi",
            # a process of the user (a script still running) makes userdel refuse
            f"    kill_runner {u}",
            f"    userdel {u} || {{ sleep 1; kill_runner {u}; userdel {u}; }} || exit 1",
            "  else",
            f'    echo "{user} was not created by Dango and was kept"',
            "  fi",
            "fi",
        ]
    )


def remove_leftovers_cmd() -> str:
    """The root shell script that removes the pieces listed in this module's docstring."""
    q = runner_scripts.q
    lines = [
        runner_procs.functions(),
        "systemctl disable --now dango-backup.timer >/dev/null 2>&1 || true",
        "systemctl stop --no-block dango-backup.service >/dev/null 2>&1 || true",
        *(_remove_user(user, HOMES[user]) for user in USERS),
        f"systemctl disable --now {runner_scripts.UNIT_NAME} >/dev/null 2>&1 || true",
        f"{runner_scripts.NFT_BIN} delete table inet {runner_scripts.NFT_TABLE}"
        " >/dev/null 2>&1 || true",
        f"rm -f {' '.join(q(p) for p in FILES)} || exit 1",
        f"rm -rf {' '.join(q(p) for p in DIRECTORIES)} || exit 1",
        "systemctl daemon-reload >/dev/null 2>&1 || true",
    ]
    return "\n".join(lines) + "\n"


REMOVE_LEFTOVERS_CMD = remove_leftovers_cmd()
