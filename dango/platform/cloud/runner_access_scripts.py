"""dango/platform/cloud/runner_access_scripts.py

Shell-text builders for what the runner users may read and write inside the project, and
for the post-install verification.  Pure text, nothing here is run or called yet.

The permission scripts act on paths the service account owns, so they are meant to run
as that account (``runuser -u dango --``, see ``runner_scripts.as_service_user``): an
owner may set modes and ACLs, and root never follows a link that account controls.  Each
managed path is refused when it is a symlink; ``data`` may legitimately be one (block
storage), and then the ACL goes on its target.  The verification script runs as root
and only reads the project, apart from commands wrapped in ``runuser``.
"""

from __future__ import annotations

import posixpath
from collections.abc import Sequence

from dango.platform.cloud import runner_persistence as persistence
from dango.platform.cloud import runner_procs
from dango.platform.cloud.runner_scripts import (
    FORBIDDEN_GROUPS,
    NB_USER,
    RESERVED_IDS,
    RUN_USER,
    RUNNER_USERS,
    SAFE_PATH,
    SERVICE_USER,
    SRV_DIR,
    UID_MAX,
    UID_MIN,
    q,
    runner_dir,
)
from dango.platform.run_as import PYTHON

PROJECT_SUBDIR = "project"
#: Absolute paths (besides the project) the runners are denied by ACL.
HOME_DIR = "/home/dango"
_DENY = f"u:{RUN_USER}:---,u:{NB_USER}:---"
#: Named-user entries for the notebook directory (``d:`` entries are inherited).
NOTEBOOKS_ACL = f"u:{NB_USER}:rwx,d:u:{NB_USER}:rwx,d:u:{SERVICE_USER}:rwx,d:m::rwx,m::rwx"
NOTEBOOK_FILE_ACL = f"u:{NB_USER}:rw,m::rw"
#: Default ACL for the snapshot directory: new files stay readable by group ``dango-nb`` only.
SNAPSHOT_DEFAULT_ACL = "d:u::rwx,d:g::r-x,d:o::---"
#: Exit status of :func:`notebooks_report_script` when it found directories that were skipped.
UNREADABLE_EXIT = 9
#: Start of the warning shown when :func:`notebooks_acl_script` skipped runner-made directories.
NOTEBOOKS_SKIPPED_WARNING = (
    "Notebook directories the service account cannot read were skipped; isolation is not "
    "affected. To remove one, run chmod -R u+rwx on it and delete it from a notebook, or on the "
    f"server as root run rm -rf {SRV_DIR}/{PROJECT_SUBDIR}/<path> (paths are relative to "
    f"{SRV_DIR}/{PROJECT_SUBDIR})"
)
#: Shell lines that put find's "this directory is not readable and searchable" test in ``$@``.
#: GNU find tests it inside find (``access(2)``, no process); another find (macOS, BSD) gets the
#: same test as one ``test`` process per directory, which is correct but slow.
_UNREADABLE_TEST = [
    "if find / -maxdepth 0 -readable >/dev/null 2>&1; then",
    "  set -- '(' ! -readable -o ! -executable ')'",
    "else",
    "  set -- ! -execdir test -r '{}' -a -x '{}' ';'",
    "fi",
]


def project_dir(srv_dir: str = SRV_DIR) -> str:
    """The project directory under *srv_dir*."""
    return f"{srv_dir}/{PROJECT_SUBDIR}"


def project_permission_script(project: str | None = None, srv_dir: str = SRV_DIR) -> str:
    """Modes and deny ACLs for the project, to run as the service account.

    ``.dango`` and ``.dlt`` 0700, ``.env`` 0600, deny ACL for both runners on those and on
    the service account's home, ``data`` denied to the notebook runner only, and the
    snapshot directory's default ACL.  Missing protected paths (``.dango``, ``.dango/state``,
    ``.dlt``, ``.env``, ``data``, ``notebooks``) are created first, so a later writer lands
    inside an already denied path; a ``data`` symlink (block storage) gets the ACL on its
    target.  Exits 3 for a symlink at a managed path and non-zero
    when ``setfacl`` fails (no ACL support means no isolation).
    """
    proj = project if project is not None else project_dir(srv_dir)
    snap = f"{runner_dir(srv_dir)}/snapshots"
    return (
        "\n".join(
            [
                "set -eu",
                SAFE_PATH.rstrip("\n"),
                f"P={q(proj)}",
                f"SNAP={q(snap)}",
                f"H={q(HOME_DIR)}",
                'for p in "$P/.dango" "$P/.dlt" "$P/.env" "$P/notebooks" "$SNAP" "$H"; do',
                '  if [ -L "$p" ]; then echo "refusing: $p is a symlink" >&2; exit 3; fi',
                "done",
                # create what is missing first, so later writers land inside denied paths
                'if [ -L "$P/.dango/state" ]; then echo "refusing: state is a symlink" >&2; exit 3; fi',
                'for d in "$P/.dango" "$P/.dango/state" "$P/.dlt"; do',
                '  [ -d "$d" ] || mkdir "$d"; chmod 0700 "$d"',
                "done",
                '[ -e "$P/.env" ] || (umask 077; : >"$P/.env")',
                'chmod 0600 "$P/.env"',
                '[ -e "$P/data" ] || [ -L "$P/data" ] || mkdir -m 0755 "$P/data"',
                'mkdir -p "$P/notebooks"',
                'for p in "$P/.dango" "$P/.dlt" "$P/.env"; do',
                f'  setfacl -m {_DENY} "$p"',
                "done",
                f'[ ! -d "$H" ] || setfacl -m {_DENY} "$H"',
                'if [ -L "$P/data" ]; then d=$(readlink -f "$P/data") || d=""; else d="$P/data"; fi',
                f'[ ! -d "$d" ] || setfacl -m u:{NB_USER}:--- "$d"',
                f'setfacl -m {SNAPSHOT_DEFAULT_ACL} "$SNAP"',
            ]
        )
        + "\n"
    )


def notebooks_acl_script(project: str | None = None, srv_dir: str = SRV_DIR) -> str:
    """Notebook-runner ACL on ``notebooks/``, its subdirectories and its ``.py`` files.

    Run as the service account; also the re-apply script after a restore recreates the
    directory.  Files under a ``__marimo__`` directory (the restored session cache) get the
    file ACL as well as ``.py`` files.  Only what the service account owns, and files with a
    single link, are changed (an ACL on a runner's own file
    is refused by the kernel and means nothing).  The walk uses ``find -P`` and ``-execdir``
    (``setfacl -P ./name`` in the entry's own directory), so a directory swapped for a link
    after it was listed is never entered by name; the remaining last-component window is closed
    by running only while no runner process exists (:func:`quiesce_script`).

    A path a notebook runner planted never blocks the pass.  A directory the service account owns
    but cannot read (left that way by a failed restore) gets ``u+rwx`` for its owner and is then
    processed.  One owned by someone else and unreadable is pruned: not entered, not changed
    (:func:`notebooks_report_script` names it).  A ``setfacl`` failure is still fatal.
    """
    proj = project if project is not None else project_dir(srv_dir)
    return (
        "\n".join(
            [
                "set -eu",
                SAFE_PATH.rstrip("\n"),
                f"N={q(proj)}/notebooks",
                'if [ -L "$N" ]; then echo "refusing: $N is a symlink" >&2; exit 3; fi',
                'mkdir -p "$N"',
                f'setfacl -m {NOTEBOOKS_ACL} "$N"',
                "me=$(id -u)",
                *_UNREADABLE_TEST,
                'find -P "$N" -mindepth 1 -type d ! -user "$me" "$@" -prune -o'
                ' -type d -user "$me" "$@" -execdir chmod u+rwx {} \\;',
                'find -P "$N" -mindepth 1 -type d "$@" -prune -o'
                f' -type d -user "$me" -execdir setfacl -P -m {NOTEBOOKS_ACL} {{}} + -o'
                f" -type f -user \"$me\" -links 1 -name '*.py'"
                f" -execdir setfacl -P -m {NOTEBOOK_FILE_ACL} {{}} + -o"
                f" -type f -user \"$me\" -links 1 -path '*/__marimo__/*'"
                f" -execdir setfacl -P -m {NOTEBOOK_FILE_ACL} {{}} +",
            ]
        )
        + "\n"
    )


def notebooks_report_script(project: str | None = None, srv_dir: str = SRV_DIR) -> str:
    """Name the directories under ``notebooks/`` that :func:`notebooks_acl_script` had to skip.

    Run as the service account after it.  Read-only: it never changes or enters anything.
    Exits 0 with no output when nothing was skipped; otherwise exits :data:`UNREADABLE_EXIT`
    and its last line on stderr lists up to five paths (relative to the project, printable
    characters only, so a hostile name cannot inject terminal escapes) and says when there
    are more.
    """
    proj = project if project is not None else project_dir(srv_dir)
    return (
        "\n".join(
            [
                "set -eu",
                SAFE_PATH.rstrip("\n"),
                f"P={q(proj)}",
                'N="$P/notebooks"',
                '{ [ -d "$N" ] && [ ! -L "$N" ]; } || exit 0',
                *_UNREADABLE_TEST,
                'list=$(find -P "$N" -mindepth 1 -type d "$@" -prune -print | head -n 6)',
                '[ -n "$list" ] || exit 0',
                "n=$(printf '%s\\n' \"$list\" | wc -l)",
                'names=$(printf \'%s\\n\' "$list" | head -n 5 | cut -c "$((${#P} + 2))-"'
                " | tr '\\n' ',' | tr -c '[:print:]' '?')",
                "names=${names%,}",
                '[ "$n" -lt 6 ] || names="$names, and more"',
                'echo "unreadable: $names" >&2',
                f"exit {UNREADABLE_EXIT}",
            ]
        )
        + "\n"
    )


def ownership_precheck_script(
    srv_dir: str = SRV_DIR,
    *,
    owner: str = "root",
    paths: Sequence[str] | None = None,
) -> str:
    """Root-side check, first of all steps: ``/``, ``/srv`` and *srv_dir* are trusted.

    Each path must exist, not be a symlink, belong to *owner* and be writable by neither group
    nor others.  Otherwise the service account could swap what root is about to create or
    ``chown`` under *srv_dir*.  Exits 7 and prints the path.  *paths* is for tests.
    """
    wanted = list(paths) if paths is not None else ["/", posixpath.dirname(srv_dir), srv_dir]
    unique = list(dict.fromkeys(wanted))
    listing = " ".join(q(p) for p in unique)
    return (
        "\n".join(
            [
                "set -eu",
                f"for p in {listing}; do",
                '  [ -e "$p" ] || { echo "ownership check: $p is missing" >&2; exit 7; }',
                f'  hit=$(find "$p" -maxdepth 0 \\( -type l -o ! -user {q(owner)}'
                " -o -perm -0020 -o -perm -0002 \\) -print)"
                ' || { echo "ownership check of $p failed" >&2; exit 7; }',
                '  [ -z "$hit" ] || { echo "refusing: $p is a link, not owned by'
                f' {owner}, or writable by others" >&2; exit 7; }}',
                "done",
            ]
        )
        + "\n"
    )


def quiesce_script(
    *,
    stop_web: bool = True,
    paths: persistence.PersistencePaths = persistence.DEFAULT_PATHS,
) -> str:
    """Root-side: make sure no runner process exists, optionally after stopping ``dango-web``.

    Permissions are re-applied only while no runner can race them.  A runner could otherwise
    start fresh processes outside ``dango-web`` (cron, ``at``, a lingering systemd user), so the
    crontab, ``at`` jobs and lingering are cleared first and again after the kill; user units and
    autostart entries in the runner homes are removed once nothing runs.  Then the processes of
    both runner users are killed until none is left; exits 8 when one survives or ``dango-web``
    is still active after its stop.  Another container's process that runs under the same uid
    number (host user namespace, its own PID namespace or root) is neither killed nor waited
    for; anything that cannot be told apart counts (``runner_procs``).  Users that do not exist yet, and an account of
    that name setup did not create (``runner_scripts.runner_account_check``; setup refuses it, so
    no code runs as it), are skipped: their processes, jobs and home are left alone.
    """
    lines = ["set -u"]
    if stop_web:
        lines.append("systemctl stop dango-web >/dev/null 2>&1 || true")
        lines.append(
            "if systemctl is-active --quiet dango-web; then"
            ' echo "dango-web is still running" >&2; exit 8; fi'
        )
    lines.append(persistence.cleanup_before_kill(paths))
    lines += [
        runner_procs.functions(),
        f"for u in {' '.join(RUNNER_USERS)}; do",
        persistence.RUNNER_ACCOUNT_OR_SKIP,
        "  n=0",
        '  while [ -n "$(runner_pids "$u")" ]; do',
        '    [ "$n" -lt 25 ] || { echo "processes of $u are still running" >&2; exit 8; }',
        '    kill_runner "$u"',
        "    n=$((n+1)); sleep 0.2",
        "  done",
        "done",
    ]
    lines.append(persistence.cleanup_after_kill(paths))
    return "\n".join(lines) + "\n"


def code_permission_checks(project: str | None = None, srv_dir: str = SRV_DIR) -> str:
    """Verify fragment: pushed code and the venv cannot be changed by others or by a runner.

    Fails (via the caller's ``fail``) when something under ``scripts``, ``custom_sources``,
    ``dbt`` or ``.dango`` is other-writable, when either runner can write those directories,
    or when the venv has group- or other-writable entries.  Symlinks are skipped (their own
    mode is meaningless).
    """
    proj = project if project is not None else project_dir(srv_dir)
    users = " ".join(RUNNER_USERS)
    return (
        "\n".join(
            [
                f"P={q(proj)}",
                f"V={q(srv_dir + '/venv')}",
                'for d in "$P/scripts" "$P/custom_sources" "$P/dbt" "$P/.dango"; do',
                '  [ -e "$d" ] || continue',
                '  hit=$(find "$d" ! -type l -perm -0002 -print 2>/dev/null | head -n 1)',
                '  [ -z "$hit" ] || fail "$hit is writable by everyone"',
                f"  for u in {users}; do",
                '    if runuser -u "$u" -- test -w "$d"; then fail "$u can write $d"; fi',
                "  done",
                "done",
                'if [ -d "$V" ]; then',
                '  hit=$(find "$V" ! -type l \\( -perm -0002 -o -perm -0020 \\) -print 2>/dev/null'
                " | head -n 1)",
                '  [ -z "$hit" ] || fail "$hit in the venv is writable by group or others"',
                f"  for u in {users}; do",
                '    if runuser -u "$u" -- test -w "$V"; then fail "$u can write the venv"; fi',
                "  done",
                "fi",
            ]
        )
        + "\n"
    )


def protected_path_checks(project: str | None = None, srv_dir: str = SRV_DIR) -> str:
    """Verify fragment: the protected paths have their modes and both runners are shut out."""
    proj = project if project is not None else project_dir(srv_dir)
    users = " ".join(RUNNER_USERS)
    return (
        "\n".join(
            [
                f"P={q(proj)}",
                'for p in "$P/.dango" "$P/.dlt"; do',
                '  [ "$(stat -c %a "$p")" = 700 ] || fail "$p mode is not 700"',
                "done",
                '[ "$(stat -c %a "$P/.env")" = 600 ] || fail "$P/.env mode is not 600"',
                'for p in "$P/.dango" "$P/.dlt" "$P/.env"; do',
                f"  for u in {users}; do",
                '    if runuser -u "$u" -- test -r "$p"; then fail "$u can read $p"; fi',
                '    if runuser -u "$u" -- test -x "$p"; then fail "$u can reach $p"; fi',
                "  done",
                "done",
            ]
        )
        + "\n"
    )


def hardlink_protection_check(sysctl_file: str = "/proc/sys/fs/protected_hardlinks") -> str:
    """Verify fragment: root's recursive chown is only safe with ``fs.protected_hardlinks=1``."""
    return (
        f'[ "$(sed -n 1p {q(sysctl_file)} 2>/dev/null)" = 1 ] || fail "fs.protected_hardlinks is not 1:'
        " root chown over service-writable directories could follow a hard link to a root file."
        ' Run: sysctl -w fs.protected_hardlinks=1"\n'
    )


def subordinate_ids_check(etc: str = "/etc") -> list[str]:
    """Verify loop lines (``$u`` set, ``fail`` defined): the runner has no subordinate id range.

    A range line names its owner by login name or by uid number; both are checked.

    ``users_script`` creates the runners without one and removes any they have; a range would
    let runner code (with ``newuidmap``) run under ids no runner rule covers.
    """
    files = " ".join(q(f"{etc}/{name}") for name in ("subuid", "subgid"))
    return [
        '  i=$(id -u "$u" 2>/dev/null) || i=',
        f"  for f in {files}; do",
        '    if grep -q "^$u:" "$f" 2>/dev/null'
        ' || { [ -n "$i" ] && grep -q "^$i:" "$f" 2>/dev/null; }; then',
        '      fail "$u has subordinate ids in $f"',
        "    fi",
        "  done",
    ]


def verify_script(project: str | None = None, srv_dir: str = SRV_DIR) -> str:
    """Root-side checks that isolation works; prints each failure and exits 1 if any.

    1. ``isolated_run --check-only`` exits 0 as each runner, started the way the service does;
    2. neither runner has a sudo entry;
    3. runners are in none of the forbidden groups;
    4. runner ids are in range, not reserved, and 61000/61001 have no host entry;
    5. the container uids can still read ``data`` (other bits ``r-x``);
    6. ``setfacl`` works on the project filesystem;
    7. a runner cannot persist code: ``crontab``/``at`` refused, no lingering, no user units;
       and it has no subordinate uid/gid range (``/etc/subuid``, ``/etc/subgid``);
    8. ``fs.protected_hardlinks`` is 1 (root chowns trees the service users can write).
    """
    proj = project if project is not None else project_dir(srv_dir)
    reserved = "|".join(str(i) for i in RESERVED_IDS)
    forbidden = " ".join(FORBIDDEN_GROUPS)
    users = " ".join(RUNNER_USERS)
    probe = (
        't=$(mktemp "$1/.acl-probe.XXXXXX") || exit 1; '
        f'setfacl -m u:{NB_USER}:r "$t"; rc=$?; rm -f "$t"; exit $rc'
    )
    return (
        "\n".join(
            [
                "set -u",
                f"P={q(proj)}",
                "bad=0",
                'fail() { echo "verify: $*" >&2; bad=1; }',
                f"for r in script:{RUN_USER} nb:{NB_USER}; do",
                "  role=${r%%:*}; user=${r#*:}",
                f'  out=$(cd / && runuser -u {SERVICE_USER} -- sudo -n -u "$user" {PYTHON} -I -m'
                ' dango.runtime.isolated_run --role "$role" --cwd "$P" --check-only 2>&1)'
                ' || fail "check-only failed as $user: $out"',
                "done",
                f"for u in {users}; do",
                '  if runuser -u "$u" -- sudo -n -l >/dev/null 2>&1; then fail "$u has sudo rights"; fi',
                '  out=$(sudo -n -l -U "$u" 2>&1 || true)',
                '  case "$out" in *"may run the following"*) fail "$u has a sudo rule";; esac',
                '  for g in $(id -nG "$u"); do',
                f'    case " {forbidden} " in *" $g "*) fail "$u is in group $g";; esac',
                "  done",
                '  for v in "$(id -u "$u")" "$(id -g "$u")"; do',
                f'    case "$v" in {reserved}) fail "$u has reserved id $v";; esac',
                f'    [ "$v" -ge {UID_MIN} ] && [ "$v" -lt {UID_MAX} ] || fail "$u id $v out of range"',
                "  done",
                '  [ "$(getent group "$(id -g "$u")" | cut -d: -f1)" = "$u" ] || fail "$u group id is shared"',
                *subordinate_ids_check(),
                "done",
                "for i in 61000 61001; do",
                '  [ -z "$(getent group "$i")" ] || fail "group id $i is in use on the host"',
                "done",
                'if [ -L "$P/data" ]; then d=$(readlink -f "$P/data") || d=""; else d="$P/data"; fi',
                'if [ -d "$d" ]; then',
                "  for m in 61000 999; do",
                "    if command -v setpriv >/dev/null 2>&1; then",
                "      setpriv --reuid=$m --regid=$m --clear-groups sh -c"
                ' \'test -r "$1" && test -x "$1"\' _ "$d"'
                ' || fail "uid $m cannot read data"',
                "    else",
                '      o=$(stat -c %a "$d" | tail -c 2)',
                '      [ "$((o & 5))" -eq 5 ] || fail "data lacks other r-x"',
                "    fi",
                "  done",
                f'  runuser -u {NB_USER} -- test -x "$d" && fail "dango-nb can reach data"',
                "fi",
                protected_path_checks(proj).rstrip("\n"),
                code_permission_checks(proj, srv_dir).rstrip("\n"),
                persistence.persistence_checks().rstrip("\n"),
                hardlink_protection_check().rstrip("\n"),
                f'runuser -u {SERVICE_USER} -- sh -c {q(probe)} _ "$P/notebooks"'
                ' || fail "setfacl does not work on the project filesystem"',
                'exit "$bad"',
            ]
        )
        + "\n"
    )
