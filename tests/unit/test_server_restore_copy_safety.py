"""tests/unit/test_server_restore_copy_safety.py

How a server restore's copies stay safe beside a client that stopped waiting and a full disk.

Metabase's H2 files are copied next to themselves and renamed into place (SSH and Spaces paths),
so a full disk never leaves them half-written.  Every restore copy command takes its shared lock on
staging, with or without the sync-lock holder (a server still on 1.0.14 has none), so a cleanup
never deletes staging under a running copy.  The restart guard waits for that lock before it starts
the site.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from dango.exceptions import CloudProvisioningError
from tests.factories import backup_shell
from tests.factories.backup_shell import run_spaces_restore
from tests.factories.server_restore_copy import (
    _PARTIAL_CP,
    _SLOW_CP,
    _TOP,
    _archive,
    _ClientGivesUp,
    _project,
    _run,
    _server,
    _spaces_content,
    _warehouse_value,
)

pytestmark = pytest.mark.unit

_B = "dango.platform.cloud.backup"


@pytest.fixture
def disk_fills_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every ``cp`` of the file named in ``PARTIAL_CP_NAME`` keeps 4 KiB and fails (full disk)."""
    monkeypatch.setattr(backup_shell, "_CP_SHIM", _PARTIAL_CP)
    yield


def _finish(processes: list[subprocess.Popen[str]]) -> None:
    for process in processes:
        process.wait(timeout=60)


# --- case 3: Metabase's H2 files are renamed into place ---------------------------------------


def test_a_full_disk_on_the_metabase_copy_leaves_the_old_h2_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None
) -> None:
    from dango.platform.cloud.backup_restore import restore_volume_file_cmd

    monkeypatch.setenv("PARTIAL_CP_NAME", "metabase.db.mv.db")
    src = tmp_path / "staging" / "metabase.db.mv.db"
    src.parent.mkdir()
    src.write_bytes(b"archive" * 2000)
    volume = tmp_path / "volume"
    volume.mkdir()
    (volume / "metabase.db.mv.db").write_bytes(b"live" * 3000)
    done = _run(restore_volume_file_cmd(str(src), str(volume), "metabase.db.mv.db"), tmp_path / "s")
    assert done.returncode != 0
    assert (volume / "metabase.db.mv.db").read_bytes() == b"live" * 3000
    assert not list(volume.glob("*.restore-tmp"))


def test_the_metabase_copy_keeps_the_file_mode_and_refuses_a_directory(tmp_path: Path) -> None:
    from dango.platform.cloud.backup_restore import restore_volume_file_cmd

    src = tmp_path / "staging" / "metabase.db.mv.db"
    src.parent.mkdir()
    src.write_bytes(b"archive")
    src.chmod(0o644)
    volume = tmp_path / "volume"
    volume.mkdir()
    (volume / "metabase.db.mv.db").write_bytes(b"live")
    (volume / "metabase.db.mv.db").chmod(0o600)
    done = _run(restore_volume_file_cmd(str(src), str(volume), "metabase.db.mv.db"), tmp_path / "s")
    assert done.returncode == 0, done.stderr
    assert (volume / "metabase.db.mv.db").read_bytes() == b"archive"
    assert (volume / "metabase.db.mv.db").stat().st_mode & 0o777 == 0o600

    (volume / "metabase.db.trace.db").mkdir()
    done = _run(
        restore_volume_file_cmd(str(src), str(volume), "metabase.db.trace.db"), tmp_path / "s"
    )
    assert done.returncode != 0
    assert not list((volume / "metabase.db.trace.db").iterdir())


def test_a_full_disk_on_the_spaces_metabase_copy_leaves_the_old_h2_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disk_fills_on: None
) -> None:
    monkeypatch.setenv("PARTIAL_CP_NAME", "metabase.db.mv.db")
    project = _project(tmp_path)
    _spaces_content(tmp_path)
    h2 = tmp_path / _TOP / "metabase" / "metabase.db.mv.db"
    h2.parent.mkdir()
    h2.write_bytes(b"archive" * 2000)
    volume = tmp_path / "volume"
    volume.mkdir()
    (volume / "metabase.db.mv.db").write_bytes(b"live" * 3000)
    with pytest.raises(CloudProvisioningError):
        run_spaces_restore(tmp_path, project, _TOP, metabase_vol=volume)
    assert (volume / "metabase.db.mv.db").read_bytes() == b"live" * 3000
    assert not list(volume.glob("*.restore-tmp"))


# --- case 4: the copy lock does not depend on the sync-lock holder -----------------------------


def test_without_the_sync_lock_holder_a_running_copy_still_keeps_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server whose Dango has no sync locks (1.0.14): the client gives up, the copy finishes."""
    from dango.platform.cloud.backup import restore_from_archive
    from dango.platform.cloud.restore_source_locks import UNSUPPORTED_WARNING, ServerSyncLocks

    monkeypatch.setattr(backup_shell, "_CP_SHIM", _SLOW_CP)
    monkeypatch.setattr(f"{_B}.COPY_WAIT_SECONDS", 1, raising=False)
    project = _project(tmp_path)
    ssh = _ClientGivesUp(tmp_path / "shim")
    try:
        with (
            _server(tmp_path, project),
            patch(
                f"{_B}.hold_over_ssh",
                return_value=ServerSyncLocks(warning=UNSUPPORTED_WARNING),
            ),
            patch("dango.platform.cloud.runner_reapply.reapply"),
            pytest.raises(CloudProvisioningError),
        ):
            restore_from_archive(ssh, str(_archive(tmp_path)))
    finally:
        _finish(ssh.running)
    assert _warehouse_value(project) == ["archive"], "staging was deleted under the running copy"
    copy = next(c for c in ssh.commands if ".restore-tmp" in c)
    assert re.search(r"exec 9<\S*dango-restore-staging-\S* && flock -s 9 && ", copy), copy[:200]


# --- case 5: the restart guard waits for a copy holding staging -------------------------------


def test_the_restart_guard_waits_for_the_copy_lock_before_it_starts_the_site() -> None:
    from dango.platform.cloud.service_guard import STAGING_PATTERN, copy_wait_cmd, guard_script

    script = guard_script("/run/marker")
    wait = copy_wait_cmd(STAGING_PATTERN)
    assert wait in script
    assert script.index(wait) < script.index("systemctl start dango-web")


def test_the_guard_script_never_counts_itself_as_a_running_step() -> None:
    from dango.platform.cloud.service_guard import BUSY_PATTERN, guard_script

    assert not re.search(BUSY_PATTERN, guard_script("/run/dango-service-guard-fired-x"))


def test_the_copy_wait_blocks_while_a_copy_holds_staging(tmp_path: Path) -> None:
    from dango.platform.cloud.service_guard import copy_wait_cmd

    staging = tmp_path / "dango-restore-staging-abc"
    staging.mkdir()
    (tmp_path / "dango-restore-staging-gone").mkdir()  # a leftover nobody holds
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
            "fcntl.flock(fd, fcntl.LOCK_SH)\n"
            "print('held', flush=True)\n"
            "time.sleep(1.5)\n",
            str(staging),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
    env = backup_shell.shim_env(tmp_path / "shim")
    started = time.monotonic()
    done = subprocess.run(
        ["/bin/sh", "-c", copy_wait_cmd(f"{tmp_path}/dango-restor[e]-staging-*") + " echo free"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    holder.wait(timeout=30)
    assert done.stdout.strip() == "free", done.stderr
    assert time.monotonic() - started >= 1.0, "the site would start beside the running copy"
