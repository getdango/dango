"""dango/platform/cloud/rsync_transport.py

rsync over system ssh that verifies the host key SSHManager pinned (never skips the check).

rsync uses OpenSSH, not paramiko.  It is pointed at the same known_hosts file
paramiko pinned the server into, with ``StrictHostKeyChecking=yes``, so a
server presenting any other key is refused.  The target must already be
pinned (paramiko connects first); rsync never adds keys itself.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from dango.exceptions import CloudProvisioningError, CloudSSHError
from dango.platform.cloud.project_files import AS_DANGO

if TYPE_CHECKING:
    from dango.platform.cloud.ssh import SSHManager


def native_windows() -> bool:
    """True on Windows itself (not WSL, which reports Linux)."""
    return sys.platform == "win32"


def require_push_supported() -> None:
    """Refuse, before anything is created or changed, where ``rsync`` cannot be used.

    ``dango deploy`` and ``dango remote push`` send files with ``rsync``, which native Windows
    does not provide (and which can read ``C:\\...`` as a host name).  They work from WSL.

    Raises:
        CloudProvisioningError: On native Windows.
    """
    if native_windows():
        raise CloudProvisioningError(
            "dango deploy and dango remote push cannot run on Windows itself: they send files "
            "with rsync, which Windows does not provide. Run them from WSL (Windows Subsystem "
            "for Linux), or from a macOS or Linux computer. Nothing was created or changed."
        )


@dataclass(frozen=True)
class RsyncTarget:
    """Host-key settings for rsync, taken from a connected SSHManager."""

    known_hosts_path: Path
    legacy_known_hosts_paths: list[Path]
    port: int
    username: str = "root"


def rsync_target(ssh: SSHManager, remote_host: str) -> RsyncTarget:
    """Return rsync's host-key settings for *remote_host* via *ssh*.

    Raises:
        CloudProvisioningError: If *remote_host* is not the host *ssh* connected to.
    """
    if ssh.host is not None and ssh.host != remote_host:
        raise CloudProvisioningError(
            f"rsync target {remote_host!r} does not match the verified SSH host {ssh.host!r}"
        )
    return RsyncTarget(
        known_hosts_path=ssh.known_hosts_path,
        legacy_known_hosts_paths=list(ssh.legacy_known_hosts_paths),
        port=ssh.port or 22,
        username=ssh.username or "root",
    )


def _build_rsync_ssh_arg(ssh_key_path: Path, known_hosts_path: Path, port: int = 22) -> str:
    """Build the ``-e`` argument: verify the host against the paramiko-pinned known_hosts.

    Raises:
        CloudProvisioningError: If a path contains a quote character, or the known_hosts
            path contains ``$`` (ssh would expand it).
    """
    from dango.platform.cloud.ssh import ssh_argv_path, ssh_config_path

    try:
        key = ssh_argv_path(ssh_key_path)
        known_hosts = ssh_config_path(known_hosts_path)
    except CloudSSHError as exc:
        raise CloudProvisioningError(str(exc)) from exc
    # rsync splits -e on whitespace and strips one level of quotes: the single quotes
    # keep the option together for rsync, the double quotes keep ssh from splitting.
    return (
        f'ssh -i "{key}" -p {int(port)} -o StrictHostKeyChecking=yes '
        f"-o 'UserKnownHostsFile=\"{known_hosts}\"' -o BatchMode=yes"
    )


def _require_pinned_host(
    known_hosts_path: Path, legacy_paths: Sequence[Path], host: str, port: int
) -> None:
    """Raise unless *host* has a pinned key in *known_hosts_path* (legacy pins carried over)."""
    from dango.platform.cloud.ssh import ensure_host_pinned, host_key_name

    name = host_key_name(host, port)
    try:
        pinned = ensure_host_pinned(known_hosts_path, legacy_paths, name)
    except CloudSSHError as exc:
        raise CloudProvisioningError(str(exc)) from exc
    if not pinned:
        raise CloudProvisioningError(
            f"Host key for {name} is not pinned in {known_hosts_path}; "
            "reconnect / re-run the command so the host key is verified first."
        )


def _special_entries(directory: str, names: list[str]) -> set[str]:
    """Names in *directory* that are not regular files, directories or links (FIFOs, sockets, devices)."""
    special = set()
    for name in names:
        mode = os.lstat(os.path.join(directory, name)).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            special.add(name)
    return special


def _normalised_copy(local_dir: Path, parent: Path) -> Path:
    """Copy *local_dir* under *parent* with server-safe modes; returns the copy.

    rsync ``-a`` keeps the source modes exactly, so a project on a shared drive, FAT or a
    ``chmod -R 777`` would reach the server writable by everyone (and the runner users could
    then change code that runs as the service account).  Directories become 0755, files 0644
    (0755 when the source had any execute bit); symlinks are kept as they are.  Done on a copy
    because not every rsync supports ``--chmod`` (the system rsync on recent macOS does not).
    """
    staged = parent / "stage"
    shutil.copytree(local_dir, staged, symlinks=True, ignore=_special_entries)
    staged.chmod(0o755)
    for root, dirs, files in os.walk(staged):
        for name in dirs:
            path = Path(root) / name
            if not path.is_symlink():
                path.chmod(0o755)
        for name in files:
            path = Path(root) / name
            if not path.is_symlink():
                path.chmod(0o755 if path.stat().st_mode & 0o111 else 0o644)
    return staged


def _rsync_directory(
    local_dir: Path,
    remote_user_host_dir: str,
    ssh_key_path: Path,
    *,
    known_hosts_path: Path,
    port: int = 22,
    legacy_known_hosts_paths: Sequence[Path] = (),
    delete: bool = True,
    dry_run: bool = False,
    run_as_service_user: bool = True,
) -> str:
    """Sync *local_dir* to *remote_user_host_dir* (``user@host:path``) via rsync.

    Returns:
        rsync stdout output.

    Raises:
        CloudProvisioningError: If the host is not pinned, or rsync exits non-zero
            (including a host key mismatch).
    """
    user_host = remote_user_host_dir.partition(":")[0]
    host = user_host.rpartition("@")[2]
    _require_pinned_host(known_hosts_path, legacy_known_hosts_paths, host, port)

    cmd: list[str] = [
        "rsync",
        "-avz",
        "-e",
        _build_rsync_ssh_arg(ssh_key_path, known_hosts_path, port),
    ]
    if run_as_service_user:
        # The server-side rsync runs as dango, so it can only touch what dango can reach:
        # a symlink planted in the project tree is replaced, never followed to a root-only file.
        cmd.append(f"--rsync-path={AS_DANGO} rsync")
    if delete:
        cmd.append("--delete")
    if dry_run:
        cmd.append("--dry-run")

    with tempfile.TemporaryDirectory(prefix="dango-rsync-") as tmp:
        try:
            staged = _normalised_copy(local_dir, Path(tmp))
        except OSError as exc:
            raise CloudProvisioningError(
                f"rsync failed: cannot prepare {local_dir}: {exc}"
            ) from exc
        # Trailing slash on source ensures contents are synced, not the dir itself
        cmd.append(f"{staged}/")
        cmd.append(remote_user_host_dir)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise CloudProvisioningError(
            f"rsync failed (exit {result.returncode}): {result.stderr.strip()}"
        )
    return result.stdout
