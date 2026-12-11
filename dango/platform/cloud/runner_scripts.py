"""dango/platform/cloud/runner_scripts.py

Pure shell-text builders for the restricted runner users (users, directories, sudoers,
loopback firewall, marker).  Nothing here runs a command or touches a file, and nothing
calls these builders yet: the server-side wiring is a later change.

Every root script is POSIX ``sh`` and touches only ``<srv>/runner/*``, users, sudoers,
nftables and the marker.  Paths the service account can write (the project, its home) are
handled by :mod:`dango.platform.cloud.runner_access_scripts` and run as that account, so
root never follows a link the service account controls.  Every builder takes ``srv_dir`` so
tests can run the text against a temp tree.
"""

from __future__ import annotations

import shlex

from dango.platform.run_as import KILL, PYTHON, RESERVED_UIDS

SRV_DIR = "/srv/dango"
SERVICE_USER = "dango"
RUN_USER = "dango-run"
NB_USER = "dango-nb"
RUNNER_USERS = (RUN_USER, NB_USER)
#: Groups a runner must never be in (any of them would undo the isolation).
FORBIDDEN_GROUPS = ("docker", "dango", "adm", "sudo", "systemd-journal")
NOLOGIN = "/usr/sbin/nologin"
UID_MIN = 1000
UID_MAX = 60000
#: Ids a runner may not have; ``RESERVED_UIDS`` is the single source (run_as).
RESERVED_IDS = tuple(sorted(RESERVED_UIDS))

SUDOERS_PATH = "/etc/sudoers.d/dango-runner"
NFT_DIR = "/etc/nftables.d"
NFT_PATH = f"{NFT_DIR}/dango-runner.nft"
NFT_TABLE = "dango_runner"
NFT_BIN = "/usr/sbin/nft"
UNIT_NAME = "dango-runner-net.service"
UNIT_PATH = f"/etc/systemd/system/{UNIT_NAME}"
#: Schema version written into the marker record.
MARKER_SCHEMA = 1
LOOPBACK_RESTRICTED = "restricted"
LOOPBACK_UNRESTRICTED = "unrestricted"
#: What the marker's ``restricted`` means: the runners cannot open connections to loopback, to any
#: address of this host, or to the Docker bridge networks (containers), except DNS and the
#: notebook's own port.
LOOPBACK_DOC = (
    "restricted: runner users cannot connect to loopback, this host's own addresses or the "
    "Docker bridge networks (DNS and the notebook port excepted); unrestricted: no firewall rules"
)

SUDOERS_TEXT = (
    "# Installed by Dango. The service account may run code as the restricted runner users,\n"
    "# never as root; the runner users get no sudo rule of their own.\n"
    "Defaults:dango !requiretty\n"
    "Defaults:dango !use_pty\n"
    f"Cmnd_Alias DANGO_RUNNER = {PYTHON} -I -m dango.runtime.isolated_run *\n"
    f"Cmnd_Alias DANGO_SIGNAL = {KILL}\n"
    f"dango ALL=({RUN_USER},{NB_USER}) NOPASSWD:SETENV: DANGO_RUNNER, DANGO_SIGNAL\n"
)

#: ``net.ipv4.ip_local_port_range`` default: where a notebook kernel's loopback listener lives.
EPHEMERAL_PORTS = "32768-60999"
PORT_RANGE_FILE = "/proc/sys/net/ipv4/ip_local_port_range"
#: Dango's fixed loopback ports: Caddy (80, 443, admin 2019), Metabase 3000, the dev server 8080,
#: dbt-docs 8081 and dango-web 8800.  A host ephemeral range may overlap them, so the notebook
#: user's ephemeral rule excludes them (the Marimo port 7805 has its own accept rule).  A test
#: ties this list to the port defaults and the Caddyfile in the code.
FIXED_LOOPBACK_PORTS = (80, 443, 2019, 3000, 8080, 8081, 8800)
_FIXED_SET = "{ " + ", ".join(str(p) for p in FIXED_LOOPBACK_PORTS) + " }"


def nft_ruleset(ports: str = EPHEMERAL_PORTS) -> str:
    """The loopback ruleset; *ports* (``A-B``) is the notebook user's ephemeral loopback range."""
    return f"""# Installed by Dango: runner users cannot connect to local services, this host or Docker networks.
add table inet {NFT_TABLE}
delete table inet {NFT_TABLE}
table inet {NFT_TABLE} {{
  chain output {{
    type filter hook output priority 0; policy accept;
    ct state established,related accept
    meta skuid {{ "{RUN_USER}", "{NB_USER}" }} ip daddr 127.0.0.0/8 udp dport 53 accept
    meta skuid {{ "{RUN_USER}", "{NB_USER}" }} ip daddr 127.0.0.0/8 tcp dport 53 accept
    meta skuid "{NB_USER}" ip daddr 127.0.0.1 tcp dport 7805 accept
    # Dango's own services use fixed ports (80, 443, 2019, 3000, 8080, 8081, 8800), outside the
    # default ephemeral range.  The notebook server's kernel connects back over loopback on an
    # ephemeral port, so dango-nb (never dango-run) may reach loopback in that range; the range is
    # the host's ephemeral range at install time (the default 32768-60999 when it cannot be read),
    # except Dango's fixed ports, which stay closed even when the host range overlaps them.  The
    # range is the host's: other local loopback services inside it are reachable by dango-nb.
    meta skuid "{NB_USER}" ip daddr 127.0.0.1 tcp dport {ports} tcp dport != {_FIXED_SET} accept
    meta skuid {{ "{RUN_USER}", "{NB_USER}" }} oifname "docker0" reject
    meta skuid {{ "{RUN_USER}", "{NB_USER}" }} oifname "br-*" reject
    meta skuid {{ "{RUN_USER}", "{NB_USER}" }} fib daddr type local reject
    meta skuid {{ "{RUN_USER}", "{NB_USER}" }} ip daddr 127.0.0.0/8 reject
    meta skuid {{ "{RUN_USER}", "{NB_USER}" }} ip6 daddr ::1 reject
  }}
}}
"""


NFT_RULESET = nft_ruleset()


def ephemeral_range_script(path: str = PORT_RANGE_FILE) -> str:
    """Shell lines (POSIX ``sh``) that set ``EP`` to the host's ephemeral port range.

    ``EP`` is ``A-B``, or ``A`` when both are equal (nft rejects ``A-A``).  Two plain integers in
    1024-65535 with ``A <= B`` are used as read; anything else (missing file, garbage, leading
    zeros, extra fields, out of bounds) gives the default with a warning on stderr.  The file is
    read with ``cat`` into a variable: dash's ``read`` consumes ``/proc`` one byte at a time and
    misreads it.  Only digits and one dash reach the ruleset.
    """
    default = EPHEMERAL_PORTS
    return (
        f"EP={default}; lo=; hi=; extra=; r=\n"
        f"[ ! -r {q(path)} ] || r=$(cat {q(path)} 2>/dev/null) || r=\n"
        "read -r lo hi extra <<DANGO_EP_RANGE || true\n"
        "$r\nDANGO_EP_RANGE\n"
        'ok=1; for v in "$lo" "$hi"; do case "$v" in\n'
        "  ''|0*|*[!0-9]*|??????*) ok=0;; esac; done\n"
        '[ -z "$extra" ] || ok=0\n'
        '[ "$ok" = 1 ] && [ "$lo" -ge 1024 ] && [ "$hi" -le 65535 ] && [ "$lo" -le "$hi" ] || ok=0\n'
        'if [ "$ok" = 1 ]; then EP="$lo-$hi"; [ "$lo" -lt "$hi" ] || EP="$lo"; else\n'
        f'  echo "warning: could not read a valid ephemeral port range from {path}; using {default}"'
        " >&2\nfi\n"
    )


NFT_UNIT = f"""[Unit]
Description=Dango runner loopback rules
DefaultDependencies=no
Wants=network-pre.target
Before=network-pre.target
Before=network.target
Conflicts=shutdown.target
Before=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={NFT_BIN} -f {NFT_PATH}
ExecStop=-{NFT_BIN} delete table inet {NFT_TABLE}

[Install]
WantedBy=multi-user.target
"""

_HEAD = "set -eu\n"

#: Drops empty and relative ``PATH`` entries: GNU ``find -execdir`` refuses to run when it finds one.
SAFE_PATH = (
    '_np=; IFS=:; for _d in $PATH; do case "$_d" in /*) _np="${_np:+$_np:}$_d";; esac; done; '
    'unset IFS; PATH="$_np"; export PATH\n'
)


def q(value: str) -> str:
    """Shell-quote *value*."""
    return shlex.quote(value)


def as_service_user(script: str) -> str:
    """Command that runs *script* as the service account (never root) via ``runuser``.

    It starts in ``/``: the SSH session's directory (``/root``) is not readable by the service
    user, and GNU ``find`` exits 1 when it cannot return to its starting directory.  ``/`` is
    root-owned, so root still runs nothing the service user can write.
    """
    return f"cd / && runuser -u {SERVICE_USER} -- sh -c {q(script)}"


def runner_dir(srv_dir: str = SRV_DIR) -> str:
    """Root-owned parent of the runner homes and the marker."""
    return f"{srv_dir}/runner"


def marker_path(srv_dir: str = SRV_DIR) -> str:
    """Path of the root-owned marker that switches isolation on."""
    return f"{runner_dir(srv_dir)}/active"


def _homes(srv_dir: str) -> dict[str, str]:
    base = runner_dir(srv_dir)
    return {RUN_USER: f"{base}/scripts", NB_USER: f"{base}/nb-home"}


def _heredoc(tmp: str, text: str, tag: str, *, expand: bool = False) -> str:
    if tag in text:
        raise ValueError("heredoc tag appears in the text")
    return f"cat >{q(tmp)} <<{tag if expand else repr(tag)}\n{text}{tag}\n"


def _guard(paths: list[str]) -> str:
    quoted = " ".join(q(p) for p in paths)
    return (
        f"for p in {quoted}; do "
        'if [ -L "$p" ]; then echo "refusing: $p is a symlink" >&2; exit 3; fi; done\n'
    )


def package_script(package: str, tool: str) -> str:
    """Install *package* when *tool* is missing (lists refreshed first); exits 6 if still absent."""
    lock = "-o DPkg::Lock::Timeout=120"
    return (
        _HEAD
        + "export DEBIAN_FRONTEND=noninteractive\n"
        + f"command -v {q(tool)} >/dev/null 2>&1 || {{ apt-get update -qq {lock}"
        + f" && apt-get install -y -qq {q(package)} {lock}; }}\n"
        + f"command -v {q(tool)} >/dev/null 2>&1"
        + f" || {{ echo {q(f'{tool} is not available')} >&2; exit 6; }}\n"
    )


def runner_base_dir_script(srv_dir: str = SRV_DIR) -> str:
    """Create ``<srv>/runner`` (root:root 0755); refuses a symlink at any managed path."""
    base = runner_dir(srv_dir)
    homes = _homes(srv_dir)
    paths = [base, *homes.values(), f"{base}/snapshots", marker_path(srv_dir)]
    return (
        _HEAD
        + _guard(paths)
        + f"install -d -o root -g root -m 0755 {q(base)}\n"
        + f"chown root:root {q(base)}\n"
        + f"chmod 0755 {q(base)}\n"
    )


def runner_account_check(srv_dir: str = SRV_DIR, etc: str = "/etc") -> str:
    """Shell function ``dango_runner <user>``: true only for a runner account setup created.

    That is: listed in ``<etc>/passwd`` (not only in a directory service), with Dango's home for
    that runner and the ``nologin`` shell, exactly as ``users_script`` creates it (the same since
    1.0.14). Setup refuses an existing account that fails it; quiesce and destroy leave such an
    account alone. The entry is matched by its last two fields as one suffix, so an odd line
    (trailing space, CR, extra field) fails the check.
    """
    homes = _homes(srv_dir)
    return "\n".join(
        [
            "dango_runner() {",
            '  case "$1" in',
            *(f"    {user}) h={q(home)} ;;" for user, home in homes.items()),
            "    *) return 1 ;;",
            "  esac",
            f'  grep -q "^$1:" {q(etc + "/passwd")} 2>/dev/null || return 1',
            '  e=$(getent passwd "$1" 2>/dev/null) || return 1',
            f'  case "$e" in *":$h:{NOLOGIN}") return 0 ;; esac',
            "  return 1",
            "}",
        ]
    )


def users_script(srv_dir: str = SRV_DIR, etc: str = "/etc") -> str:
    """Create both runner users (no login, locked password, no subordinate ids); assert the rules.

    Exits 5 when an existing account of a runner name is not one setup created
    (``runner_account_check``: an operator's own, a login shell, a home outside Dango's, one only
    in a directory service), when an id is reserved or outside 1000-59999, or when the two users
    share an id. Subordinate uid/gid ranges (``/etc/subuid``, ``/etc/subgid``) would let runner
    code run under ids that no runner rule covers, so the range ``useradd`` gives a new runner,
    and any an existing runner has (a line keyed by its name or by its uid number), is removed in
    this same step, before any runner code can run.
    (``useradd -K SUB_UID_COUNT=0`` would avoid the range, but shadow 4.8.1 on Ubuntu 22.04
    refuses it and creates no user.)
    """
    homes = _homes(srv_dir)
    reserved = "|".join(str(i) for i in RESERVED_IDS)
    lines = [_HEAD.rstrip("\n")]
    lines.append(
        'bad() { echo "runner user check failed: $*" >&2; exit 5; }\n'
        'chk() { for v in "$(id -u "$1")" "$(id -g "$1")"; do\n'
        f'    case "$v" in {reserved}) bad "$1 has reserved id $v";; esac\n'
        f'    [ "$v" -ge {UID_MIN} ] && [ "$v" -lt {UID_MAX} ] || bad "$1 id $v out of range"\n'
        "  done; }"
    )
    lines.append(runner_account_check(srv_dir, etc))
    lines.append(
        "# remove every range <file> gives user $1 (usermod <flag> first-last)\n"
        'subs() { [ -f "$2" ] || return 0\n'
        '  grep "^$1:" "$2" | while IFS=: read -r _n s c; do\n'
        '    usermod "$3" "$s-$((s + c - 1))" "$1" || exit 1\n'
        "  done; }\n"
        # a range may name its owner by uid number, which usermod does not match: drop those
        # lines under shadow's own lock (<file>.lock, made by link), then rename a new file into place
        "# remove the lines of <file> owned by uid $1, holding shadow's lock\n"
        'subs_uid() { [ -n "$1" ] && [ -f "$2" ] || return 0\n'
        '  grep -q "^$1:" "$2" || return 0\n'
        '  printf %s "$$" >"$2.$$" && ln "$2.$$" "$2.lock" 2>/dev/null'
        ' || { rm -f "$2.$$"; return 1; }\n'
        '  rm -f "$2.$$"; r=0\n'
        '  { grep -v "^$1:" "$2" >"$2.dango-new" || [ $? = 1 ]; } && chmod 0644 "$2.dango-new"'
        ' && chown 0:0 "$2.dango-new" && mv -f "$2.dango-new" "$2" || r=1\n'
        '  rm -f "$2.dango-new" "$2.lock"; return $r; }'
    )
    for user, home in homes.items():
        lines.append(
            f"getent passwd {q(user)} >/dev/null 2>&1 || useradd --no-create-home"
            f" --home-dir {q(home)} --shell {NOLOGIN} --user-group {q(user)}"
        )
        lines.append(
            f"dango_runner {q(user)} || bad "
            + q(
                f"{user} exists and was not created by Dango (expected: in {etc}/passwd,"
                f" home {home}, shell {NOLOGIN})"
            )
        )
        lines.append(
            f"subs {q(user)} {q(etc + '/subuid')} --del-subuids"
            f" && subs {q(user)} {q(etc + '/subgid')} --del-subgids"
            f' && subs_uid "$(id -u {q(user)})" {q(etc + "/subuid")}'
            f' && subs_uid "$(id -u {q(user)})" {q(etc + "/subgid")}'
            f" || bad {q('could not remove the subordinate ids of ' + user)}"
        )
        lines.append(f"passwd -l {q(user)} >/dev/null")
        lines.append(f"chk {q(user)}")
    lines.append(
        f'[ "$(id -u {RUN_USER})" != "$(id -u {NB_USER})" ] || bad \'runner users share a uid\''
    )
    return "\n".join(lines) + "\n"


def runner_dirs_script(srv_dir: str = SRV_DIR) -> str:
    """Runner homes and the snapshot directory, as root, without recursion.

    Only these exact directories are touched (never their contents).  ``snapshots`` is
    ``dango:dango-nb`` 2750: the setgid bit gives new snapshot files group ``dango-nb``, and
    the service account, as owner, can delete them.
    """
    base = runner_dir(srv_dir)
    homes = _homes(srv_dir)
    snap = f"{base}/snapshots"
    lines = [_HEAD + _guard([base, *homes.values(), snap]).rstrip("\n")]
    for user, home in homes.items():
        lines.append(f"install -d -o {user} -g {user} -m 0700 {q(home)}")
        lines.append(f"chown {user}:{user} {q(home)}")
        lines.append(f"chmod 0700 {q(home)}")
    lines.append(f"install -d -o {SERVICE_USER} -g {NB_USER} -m 0750 {q(snap)}")
    lines.append(f"chown {SERVICE_USER}:{NB_USER} {q(snap)}")
    lines.append(f"chmod 2750 {q(snap)}")
    return "\n".join(lines) + "\n"


def sudoers_install_script() -> str:
    """Install the sudoers drop-in: temp file, 0440, ``visudo -cf``, move, ``visudo -c``, rule check.

    The final ``sudo -n -l -U dango`` check catches hosts whose sudoers lacks ``@includedir``;
    a failure removes the file again, so a rejected rule is never left behind.
    """
    tmp = f"{SUDOERS_PATH}.tmp"
    fail = "echo 'sudoers check failed' >&2; exit 4"
    return (
        _HEAD
        + _guard([SUDOERS_PATH, tmp])
        + "install -d -o root -g root -m 0750 /etc/sudoers.d\n"
        + _heredoc(tmp, SUDOERS_TEXT, "DANGO_RUNNER_SUDOERS_EOF")
        + f"chown root:root {tmp}\nchmod 0440 {tmp}\n"
        + f"visudo -cf {tmp} >/dev/null || {{ rm -f {tmp}; {fail}; }}\n"
        + f"mv -f {tmp} {SUDOERS_PATH}\n"
        + f"visudo -c >/dev/null || {{ rm -f {SUDOERS_PATH}; {fail}; }}\n"
        + "sudo -n -l -U dango 2>/dev/null | grep -qF dango.runtime.isolated_run"
        + f" || {{ rm -f {SUDOERS_PATH}; echo 'sudoers rule not active' >&2; exit 4; }}\n"
    )


def nft_install_script() -> str:
    """Install the loopback rules and load them through their own oneshot unit.

    Best effort: any failure exits non-zero and the caller records ``loopback: unrestricted``.
    The system ``nftables`` configuration and the host firewall are never edited.
    """
    tmp_rules = f"{NFT_PATH}.tmp"
    tmp_unit = f"{UNIT_PATH}.tmp"
    return (
        _HEAD
        + f"[ -x {NFT_BIN} ] || {{ echo 'nft is not installed' >&2; exit 6; }}\n"
        + _guard([NFT_DIR, NFT_PATH, tmp_rules, UNIT_PATH, tmp_unit])
        + f"install -d -o root -g root -m 0755 {NFT_DIR}\n"
        + ephemeral_range_script()
        # unquoted tag: only ``${EP}`` (digits and one dash, validated above) is expanded
        + _heredoc(tmp_rules, nft_ruleset("${EP}"), "DANGO_RUNNER_NFT_EOF", expand=True)
        + f"chown root:root {tmp_rules}\nchmod 0644 {tmp_rules}\n"
        + f"{NFT_BIN} -c -f {tmp_rules} || {{ rm -f {tmp_rules}; echo 'nft rules rejected' >&2; exit 6; }}\n"
        + f"mv -f {tmp_rules} {NFT_PATH}\n"
        + _heredoc(tmp_unit, NFT_UNIT, "DANGO_RUNNER_UNIT_EOF")
        + f"chown root:root {tmp_unit}\nchmod 0644 {tmp_unit}\nmv -f {tmp_unit} {UNIT_PATH}\n"
        + "systemctl daemon-reload\n"
        + f"systemctl enable {UNIT_NAME} >/dev/null 2>&1\n"
        + f"systemctl restart {UNIT_NAME}\n"
        + f"{NFT_BIN} list table inet {NFT_TABLE} >/dev/null\n"
    )


def marker_script(srv_dir: str = SRV_DIR) -> str:
    """Write the marker LAST: a root-owned regular file nobody else can write.

    The record states whether the loopback table is actually loaded, read at write time.
    """
    base = runner_dir(srv_dir)
    marker = marker_path(srv_dir)
    tmp = f"{base}/.active.tmp"
    return (
        _HEAD
        + _guard([base, marker])
        + f"[ ! -d {q(marker)} ] || {{ echo 'marker path is a directory' >&2; exit 3; }}\n"
        + f"if nft list table inet {NFT_TABLE} >/dev/null 2>&1; then L={LOOPBACK_RESTRICTED};"
        + f" else L={LOOPBACK_UNRESTRICTED}; fi\n"
        + f"rm -f {q(tmp)}\numask 022\n"
        + f'printf \'{{"schema": {MARKER_SCHEMA}, "loopback": "%s"}}\\n\' "$L" >{q(tmp)}\n'
        + f"chown root:root {q(tmp)}\nchmod 0644 {q(tmp)}\nmv -f {q(tmp)} {q(marker)}\n"
    )


def disable_script(srv_dir: str = SRV_DIR) -> str:
    """Turn isolation off: remove the marker only (users, files and rules stay).

    Refuses a symlink at the runner directory or the marker, like the scripts that write them.
    """
    marker = marker_path(srv_dir)
    return _HEAD + _guard([runner_dir(srv_dir), marker]) + f"rm -f {q(marker)}\n"


def remove_script(srv_dir: str = SRV_DIR) -> str:
    """Disable, then remove the sudoers rule, the rules file and the unit (users stay)."""
    return (
        disable_script(srv_dir)
        + f"systemctl disable --now {UNIT_NAME} >/dev/null 2>&1 || true\n"
        + f"{NFT_BIN} delete table inet {NFT_TABLE} >/dev/null 2>&1 || true\n"
        + f"rm -f {NFT_PATH} {UNIT_PATH} {SUDOERS_PATH}\n"
        + "systemctl daemon-reload >/dev/null 2>&1 || true\n"
    )
