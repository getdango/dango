"""tests/unit/test_runner_accounts.py

The runner users step (``runner_scripts.users_script``) and the check it shares with quiesce and
destroy (``runner_account_check``): an existing runner-named account is used only when setup
created it (in ``/etc/passwd``, Dango's home, ``nologin``), and a runner never keeps a
subordinate uid/gid range. Runs under dash with recording fake tools.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from dango.platform.cloud import runner_access_scripts as access
from dango.platform.cloud import runner_scripts as rs
from tests.unit.test_runner_isolation_scripts import Sandbox

pytestmark = pytest.mark.unit


@pytest.fixture
def box(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


def _users_box(box: Sandbox, *, listed: str = "dango-run dango-nb") -> Path:
    """Fake ``id``/``getent``/``useradd``/``passwd``/``usermod``; returns the fake ``/etc``.

    ``getent`` answers with ``$RUN_HOME``/``$NB_HOME`` (default: Dango's homes) and
    ``$SHELLV``; only the users in *listed* are in the fake ``/etc/passwd``.
    """
    box.tool(
        "id",
        'case "$2" in dango-run) n=RUN;; *) n=NB;; esac\n'
        'if [ "$1" = -u ]; then eval "echo \\$${n}_UID"; else eval "echo \\$${n}_GID"; fi\n',
    )
    box.tool(
        "getent",
        'case "$2" in dango-run) h=$RUN_HOME;; *) h=$NB_HOME;; esac\n'
        "printf '%s\\n' \"$2:x:1:1::$h:$SHELLV\"\n",
    )
    for tool in ("useradd", "passwd", "usermod"):
        box.tool(tool, f'echo "{tool} $*" >>"$LOG"\n')
    etc = box.root / "etc"
    etc.mkdir(exist_ok=True)
    (etc / "passwd").write_text("".join(f"{u}:x:1:1::/x:/y\n" for u in listed.split()))
    return etc


def _users_env(box: Sandbox, **env: str) -> dict[str, str]:
    homes = rs._homes(str(box.srv))
    return {
        "RUN_UID": "1001",
        "RUN_GID": "1001",
        "NB_UID": "1002",
        "NB_GID": "1002",
        "SHELLV": rs.NOLOGIN,
        "RUN_HOME": homes["dango-run"],
        "NB_HOME": homes["dango-nb"],
        **env,
    }


@pytest.mark.parametrize(
    "env, ok",
    [
        ({}, True),
        ({"RUN_UID": "999"}, False),
        ({"NB_GID": "61000"}, False),
        ({"RUN_UID": "61001"}, False),
        ({"RUN_UID": "999999"}, False),
        ({"RUN_UID": "500"}, False),
        ({"NB_UID": "1001"}, False),
        ({"SHELLV": "/bin/bash"}, False),
        # an adopted nologin account with a home of its own (an operator's), not Dango's
        ({"RUN_HOME": "/home/dango-run"}, False),
        ({"NB_HOME": "/srv/dango/runner/nb-home/x"}, False),
    ],
)
def test_users_script_enforces_the_id_rules(box: Sandbox, env: dict[str, str], ok: bool) -> None:
    etc = _users_box(box)
    res = box.run(rs.users_script(str(box.srv), str(etc)), **_users_env(box, **env))
    assert (res.returncode == 0) is ok, res.stderr
    if not ok:
        assert res.returncode == 5


def test_users_script_refuses_an_account_only_in_a_directory_service(box: Sandbox) -> None:
    etc = _users_box(box, listed="dango-nb")
    res = box.run(rs.users_script(str(box.srv), str(etc)), **_users_env(box))
    assert res.returncode == 5
    assert "dango-run exists and was not created by Dango" in res.stderr
    assert not [c for c in box.calls() if c.startswith(("passwd", "usermod"))]


def test_users_script_removes_the_subordinate_ids_of_its_runners(box: Sandbox) -> None:
    etc = _users_box(box)
    (etc / "subuid").write_text("dango-run:100000:65536\nops:165536:65536\n")
    (etc / "subgid").write_text("ops:100000:65536\ndango-nb:231072:65536\n")
    res = box.run(rs.users_script(str(box.srv), str(etc)), **_users_env(box))
    assert res.returncode == 0, res.stderr
    assert [c for c in box.calls() if c.startswith("usermod")] == [
        "usermod --del-subuids 100000-165535 dango-run",
        "usermod --del-subgids 231072-296607 dango-nb",
    ]


def test_users_script_keeps_the_subordinate_ids_of_an_account_it_refuses(box: Sandbox) -> None:
    etc = _users_box(box)
    (etc / "subuid").write_text("dango-run:100000:65536\n")
    res = box.run(
        rs.users_script(str(box.srv), str(etc)), **_users_env(box, RUN_HOME="/home/dango-run")
    )
    assert res.returncode == 5
    assert not [c for c in box.calls() if c.startswith("usermod")]


def test_users_script_stops_when_a_range_cannot_be_removed(box: Sandbox) -> None:
    etc = _users_box(box)
    box.tool("usermod", "exit 1\n")
    (etc / "subgid").write_text("dango-nb:231072:65536\n")
    res = box.run(rs.users_script(str(box.srv), str(etc)), **_users_env(box))
    assert res.returncode == 5
    assert "could not remove the subordinate ids of dango-nb" in res.stderr


def test_users_script_creates_missing_users_locked_and_without_groups() -> None:
    text = rs.users_script()
    assert text.count("useradd --no-create-home") == 2
    assert text.count("--shell /usr/sbin/nologin --user-group") == 2
    # useradd -K SUB_UID_COUNT=0 fails on Ubuntu 22.04 (shadow 4.8.1): plain useradd, range removed
    assert "SUB_UID_COUNT" not in text and "SUB_GID_COUNT" not in text
    assert "passwd -l dango-run" in text and "passwd -l dango-nb" in text
    # usermod appears only to remove subordinate ranges, never to add groups
    usermod = [line.split() for line in text.splitlines() if line.lstrip().startswith("usermod")]
    assert [words[1] for words in usermod] == ['"$3"']
    assert not re.search(r"gpasswd|adduser|\s-G\b|-aG|--groups|docker", text)


def test_the_runner_check_is_the_same_text_in_setup_quiesce_and_destroy() -> None:
    from dango.platform.cloud import destroy_leftovers

    check = rs.runner_account_check()
    assert check in rs.users_script()
    assert check in access.quiesce_script(stop_web=False)
    assert check in destroy_leftovers.REMOVE_LEFTOVERS_CMD


def test_verify_flags_a_runner_with_subordinate_ids(box: Sandbox) -> None:
    etc = box.root / "etc"
    etc.mkdir()
    (etc / "subuid").write_text("ops:100000:65536\n")
    (etc / "subgid").write_text("dango-nb:231072:65536\n")
    script = "\n".join(
        [
            "bad=0",
            'fail() { echo "FAIL: $*"; bad=1; }',
            "for u in dango-run dango-nb; do",
            *access.subordinate_ids_check(str(etc)),
            "done",
            'exit "$bad"',
        ]
    )
    res = box.run(script)
    assert res.returncode == 1
    assert res.stdout.strip() == f"FAIL: dango-nb has subordinate ids in {etc}/subgid"
    (etc / "subgid").write_text("ops:100000:65536\n")
    assert box.run(script).returncode == 0
    assert "subordinate ids" in access.verify_script()


def test_new_runners_lose_the_range_useradd_gives_them(box: Sandbox) -> None:
    # shadow 4.8.1 (Ubuntu 22.04): useradd -K SUB_UID_COUNT=0 exits 16 and creates no user;
    # a plain useradd creates the user with a 65536-id range in /etc/subuid and /etc/subgid
    etc = _users_box(box)
    made = box.root / "made"
    made.mkdir()
    box.tool(
        "getent",
        '[ -e "$MADE/$2" ] || exit 2\n'
        'case "$2" in dango-run) h=$RUN_HOME;; *) h=$NB_HOME;; esac\n'
        "printf '%s\\n' \"$2:x:1:1::$h:$SHELLV\"\n",
    )
    box.tool(
        "useradd",
        'echo "useradd $*" >>"$LOG"\n'
        'case " $* " in *" SUB_UID_COUNT=0 "*|*" SUB_GID_COUNT=0 "*)\n'
        '  echo "useradd: Can\'t get unique subordinate UID range" >&2; exit 16;; esac\n'
        "for last; do :; done\n"
        'touch "$MADE/$last"\n'
        'n=$(wc -l <"$ETC/subuid"); s=$((100000 + n * 65536))\n'
        'echo "$last:$s:65536" >>"$ETC/subuid"; echo "$last:$s:65536" >>"$ETC/subgid"\n',
    )
    (etc / "subuid").write_text("ops:100000:65536\n")
    (etc / "subgid").write_text("ops:100000:65536\n")
    res = box.run(
        rs.users_script(str(box.srv), str(etc)),
        **_users_env(box, MADE=str(made), ETC=str(etc)),
    )
    assert res.returncode == 0, res.stderr
    calls = box.calls()
    assert [c.split()[-1] for c in calls if c.startswith("useradd")] == ["dango-run", "dango-nb"]
    assert [c for c in calls if c.startswith("usermod")] == [
        "usermod --del-subuids 165536-231071 dango-run",
        "usermod --del-subgids 165536-231071 dango-run",
        "usermod --del-subuids 231072-296607 dango-nb",
        "usermod --del-subgids 231072-296607 dango-nb",
    ]


def test_users_script_removes_ranges_keyed_by_the_runner_uid(box: Sandbox) -> None:
    # a subordinate range may name its owner by uid; usermod --del-subuids matches names only
    etc = _users_box(box)
    (etc / "subuid").write_text("1001:300000:65536\nops:100000:65536\n1002:400000:65536\n")
    (etc / "subgid").write_text("10010:500000:65536\n1002:400000:65536\n")
    res = box.run(rs.users_script(str(box.srv), str(etc)), **_users_env(box))
    assert res.returncode == 0, res.stderr
    assert (etc / "subuid").read_text() == "ops:100000:65536\n"
    assert (etc / "subgid").read_text() == "10010:500000:65536\n"
    assert sorted(p.name for p in etc.iterdir()) == ["passwd", "subgid", "subuid"]


def test_a_refused_account_keeps_its_uid_keyed_range(box: Sandbox) -> None:
    etc = _users_box(box)
    (etc / "subuid").write_text("1001:300000:65536\n")
    res = box.run(
        rs.users_script(str(box.srv), str(etc)), **_users_env(box, RUN_HOME="/home/dango-run")
    )
    assert res.returncode == 5
    assert (etc / "subuid").read_text() == "1001:300000:65536\n"


def test_a_locked_subordinate_file_stops_the_step_unchanged(box: Sandbox) -> None:
    etc = _users_box(box)
    (etc / "subuid").write_text("1001:300000:65536\n")
    (etc / "subuid.lock").write_text("1")
    res = box.run(rs.users_script(str(box.srv), str(etc)), **_users_env(box))
    assert res.returncode == 5
    assert "could not remove the subordinate ids of dango-run" in res.stderr
    assert (etc / "subuid").read_text() == "1001:300000:65536\n"
    assert (etc / "subuid.lock").read_text() == "1"


def test_verify_flags_a_range_keyed_by_the_runner_uid(box: Sandbox) -> None:
    etc = box.root / "etc"
    etc.mkdir()
    (etc / "subuid").write_text("10010:1:1\n")
    (etc / "subgid").write_text("1002:231072:65536\n")
    box.tool("id", 'case "$2" in dango-run) echo 1001;; *) echo 1002;; esac\n')
    script = "\n".join(
        [
            "bad=0",
            'fail() { echo "FAIL: $*"; bad=1; }',
            "for u in dango-run dango-nb; do",
            *access.subordinate_ids_check(str(etc)),
            "done",
            'exit "$bad"',
        ]
    )
    res = box.run(script)
    assert res.returncode == 1
    assert res.stdout.strip() == f"FAIL: dango-nb has subordinate ids in {etc}/subgid"
