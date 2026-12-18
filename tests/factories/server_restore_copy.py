"""tests/factories/server_restore_copy.py

Helpers for the server restore copy tests (``test_server_restore_copy_failure.py``,
``test_server_restore_interrupted.py``): a server project and archive, the restore run against a
local shell (``backup_shell.ShellSSH``), and ``cp`` / ``mv`` shims that fail the way a full disk,
a kill or a client that stops waiting would.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tarfile
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from dango.exceptions import CloudSSHError
from dango.platform.cloud.ssh import CommandResult
from tests.factories import backup_shell
from tests.factories.backup_shell import ShellSSH, duckdb_state, make_duckdb, make_sqlite

_B = "dango.platform.cloud.backup"
_TOP = "backup-20260101-000000"
_SAFETY = "/srv/dango/backups/deploy/pre-restore-20260101-000000.tar.gz"

#: ``cp`` that, when the file named in PARTIAL_CP_NAME is written, keeps only its first 4 KiB and
#: fails like a full disk: what an in-place copy leaves behind when the disk fills.
_PARTIAL_CP = """#!/bin/sh
for last; do :; done
if [ -n "$CP_LOG" ]; then printf '%s\\t%s\\n' "${RUNUSER_AS:-root}" "$last" >> "$CP_LOG"; fi
/bin/cp "$@" || exit $?
[ -n "$PARTIAL_CP_NAME" ] || exit 0
if [ -d "$last" ]; then t="$last/$PARTIAL_CP_NAME"; else t="$last"; fi
case "$t" in
  */"$PARTIAL_CP_NAME"|*/"$PARTIAL_CP_NAME".restore-tmp) ;;
  *) exit 0 ;;
esac
[ -f "$t" ] || exit 0
python3 -c 'import os, sys; os.truncate(sys.argv[1], 4096)' "$t"
echo "cp: $t: No space left on device" >&2
exit 1
"""


def _plain(text: str) -> str:
    return " ".join(text.split())


def _project(tmp_path: Path) -> Path:
    """A server project: live warehouse and auth.db, and dlt state in the project's ``.dlt``."""
    project = tmp_path / "project"
    make_duckdb(project / "data" / "warehouse.duckdb", "live")
    make_sqlite(project / ".dango" / "auth.db", "live")
    (project / ".dlt" / "pipelines" / "mine").mkdir(parents=True)
    (project / ".dlt" / "pipelines" / "mine" / "state.json").write_text("mine", encoding="utf-8")
    return project


def _archive(tmp_path: Path, *, warehouse: bool = True, metabase: bool = False) -> Path:
    content = tmp_path / "content" / _TOP
    (content / "dbt" / "models").mkdir(parents=True)
    if metabase:
        (content / "metabase").mkdir()
        (content / "metabase" / "metabase.db.mv.db").write_bytes(b"archive h2")
    (content / "dbt" / "models" / "m.sql").write_text("select 1\n", encoding="utf-8")
    (content / "manifest.json").write_text("{}", encoding="utf-8")
    if warehouse:
        make_duckdb(content / "data" / "warehouse.duckdb", "archive")
    make_sqlite(content / ".dango" / "auth.db", "archive")
    archive = tmp_path / "backups" / f"{_TOP}.tar.gz"
    archive.parent.mkdir(parents=True)
    with tarfile.open(archive, mode="w:gz") as tf:
        tf.add(str(content), arcname=_TOP)
    return archive


@contextmanager
def _server(tmp_path: Path, project: Path) -> Iterator[MagicMock]:
    (tmp_path / "staging-root").mkdir(exist_ok=True)
    with (
        patch(f"{_B}.PROJECT_DIR", str(project)),
        patch(f"{_B}.RESTORE_STAGING_ROOT", str(tmp_path / "staging-root")),
        patch(f"{_B}.create_backup", return_value=MagicMock(archive_path=_SAFETY)),
        patch(f"{_B}.stop_services"),
        patch(f"{_B}.start_services") as start,
        patch(f"{_B}.verify_health", return_value=True),
        patch(f"{_B}._get_metabase_volume_path", return_value=None),
    ):
        yield start


#: ``mv`` that cannot rename anything onto the warehouse (after its copy is complete).
_FAILING_MV = """#!/bin/sh
for last; do :; done
case "$last" in */data/warehouse.duckdb) echo "mv: $last: Input/output error" >&2; exit 1 ;; esac
exec /bin/mv "$@"
"""

#: ``cp`` whose copy of a directory holding PARTIAL_CP_NAME writes that file in place, keeps its
#: first 4 KiB and fails like a full disk: what the data/ merge would do to a database it copied.
_IN_PLACE_CP = """#!/bin/sh
for last; do :; done
n=$#; i=0; src=""
for a; do i=$((i+1)); [ "$i" -eq $((n - 1)) ] && src="$a"; done
if [ -n "$CP_LOG" ]; then printf '%s\\t%s\\n' "${RUNUSER_AS:-root}" "$last" >> "$CP_LOG"; fi
/bin/cp "$@" || exit $?
if [ -d "$last" ] && [ -f "$src/$PARTIAL_CP_NAME" ]; then
  python3 -c 'import os, sys; os.truncate(sys.argv[1], 4096)' "$last/$PARTIAL_CP_NAME"
  echo "cp: $last/$PARTIAL_CP_NAME: No space left on device" >&2
  exit 1
fi
"""


#: ``cp`` that kills the shell running the restore while it writes the warehouse's copy: a kill
#: (OOM, reboot) in the middle of the warehouse step.
_KILLING_CP = """#!/bin/sh
for last; do :; done
case "$last" in
  */data/warehouse.duckdb.restore-tmp) /bin/cp "$@"; kill -KILL "$PPID"; exit 137 ;;
esac
exec /bin/cp "$@"
"""

#: ``cp`` that is slow on the warehouse's copy (the client gives up meanwhile).
_SLOW_CP = """#!/bin/sh
for last; do :; done
case "$last" in
  */data/warehouse.duckdb.restore-tmp)
    if [ -n "$COPY_STARTED" ]; then : > "$COPY_STARTED"; fi
    sleep 2 ;;
esac
exec /bin/cp "$@"
"""

#: ``cp`` that removes its source once it has copied it (staging deleted under a running copy).
_SOURCE_GONE_CP = """#!/bin/sh
n=$#; i=0; src=""
for a; do i=$((i+1)); [ "$i" -eq $((n - 1)) ] && src="$a"; done
/bin/cp "$@" || exit $?
rm -f "$src"
"""


class _ClientGivesUp(ShellSSH):
    """The restore's copy command keeps running on the "server" after the client stops waiting.

    Like a Ctrl-C or the SSH read timeout: the client gets an error once the server is copying
    the warehouse (``_SLOW_CP`` says when), and the server's shell carries on.  Raising earlier
    would race the copy's own start (it takes its lock on staging first) against the cleanup.
    """

    def __init__(self, shim: Path) -> None:
        super().__init__(shim)
        self.running: list[subprocess.Popen[str]] = []
        self._started = shim / "copy-started"
        self._env["COPY_STARTED"] = str(self._started)
        self._staging_fd: int | None = None
        self._closer: weakref.finalize | None = None

    def exec_command(self, command: str, timeout: int = 60, **kwargs: object) -> CommandResult:
        if ".restore-tmp" in command and not self.running:
            self.commands.append(command)
            self.running.append(subprocess.Popen(["bash", "-c", command], env=self._env, text=True))
            deadline = time.monotonic() + 60
            while not self._started.exists() and self.running[0].poll() is None:
                if time.monotonic() > deadline:
                    raise AssertionError("the warehouse copy never started")
                time.sleep(0.05)
            # The copy holds its shared lock on staging now; keep the directory open, so the
            # lock can be checked after the cleanup has removed its path.
            locked = re.search(r"exec 9<(\S+) && flock -s 9", command)
            assert locked, "the copy command takes no lock on staging"
            self._staging_fd = os.open(shlex.split(locked.group(1))[0], os.O_RDONLY)
            self._closer = weakref.finalize(self, os.close, self._staging_fd)
            raise CloudSSHError("SSH channel error: timed out")
        return super().exec_command(command, timeout=timeout, **kwargs)

    def copy_running(self) -> bool:
        """True while the copy still holds its shared lock on staging (its files are not all
        written yet).  The copy runs in a subshell of ``keepalive``, whose outer shell only stops
        the printer and exits once the lock is let go, so that shell may still be alive here."""
        import fcntl  # POSIX only; this module is also imported on Windows

        assert self._staging_fd is not None, "the copy was never started"
        try:
            fcntl.flock(self._staging_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(self._staging_fd, fcntl.LOCK_UN)
        return False

    def close(self) -> None:
        if self._closer is not None:
            self._closer()


def _rename_onto_the_warehouse_fails(shim: Path) -> None:
    shim.mkdir(parents=True, exist_ok=True)
    (shim / "mv").write_text(_FAILING_MV, encoding="utf-8")
    (shim / "mv").chmod(0o755)


def _state_in_place(project: Path) -> bool:
    pipelines = project / ".dlt" / "pipelines"
    return (pipelines / "mine" / "state.json").is_file() and not list(
        pipelines.parent.glob("pipelines.pre-restore-*")
    )


def _warehouse_value(project: Path) -> list[str]:
    return duckdb_state(project / "data" / "warehouse.duckdb")[1]


def _no_tmp_left(project: Path) -> None:
    assert not list(project.rglob("*.restore-tmp")), "a partial copy was left in the project"


def _spaces_content(tmp_path: Path) -> None:
    content = _archive(tmp_path).parent.parent / "content" / _TOP
    content.rename(tmp_path / _TOP)


def _run(cmd: str, shim: Path) -> subprocess.CompletedProcess[str]:
    env = backup_shell.shim_env(shim)
    return subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True)
