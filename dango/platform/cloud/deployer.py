"""dango/platform/cloud/deployer.py

Push deployment workflow: lock → stop services → backup → sync → dbt → restart.

Uses a deploy lock (``/srv/dango/deploy.lock``, 30-min timeout, atomic
via ``set -C``) to prevent concurrent deployments.  ``finally`` block
always restarts services and releases the lock.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import shlex
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dango.exceptions import CloudProvisioningError
from dango.logging import get_logger
from dango.platform.cloud import compose_helper as ch
from dango.platform.cloud import deploy_lock_cmds as lock_cmds
from dango.platform.cloud.project_files import read_project_file
from dango.platform.cloud.service_guard import (
    ServiceGuard,
    ServiceGuardFiredError,
    fired_in,
    step_running_outside_web,
)

logger = get_logger(__name__)

if TYPE_CHECKING:
    from dango.platform.cloud.backup import BackupResult
    from dango.platform.cloud.file_sync import SyncResult
    from dango.platform.cloud.ssh import SSHManager
    from dango.utils.git_info import GitInfo

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEPLOY_LOCK_PATH = "/srv/dango/deploy.lock"
LOCK_TIMEOUT_MINUTES = 30
REMOTE_PROJECT_DIR = "/srv/dango/project"
VENV_BIN = "/srv/dango/venv/bin"
DBT_PROJECT_DIR = "/srv/dango/project/dbt"

#: Pattern for valid dbt model/macro names (shell-safe for SSH commands).
_SAFE_DBT_NAME = re.compile(r"[a-zA-Z0-9_]+")

#: Docker files that require ``docker compose up --build`` when changed.
_DOCKER_FILES = {"docker-compose.yml", "Dockerfile.metabase", "entrypoint.sh"}


def _render_needed(synced_files: list[str]) -> bool:
    """True when a synced file feeds the server compose render (Docker files, plugins, project.yml)."""
    return any(
        f in _DOCKER_FILES or f == ".dango/project.yml" or f.startswith("metabase-plugins")
        for f in synced_files
    )


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


class DeployLockHeldError(CloudProvisioningError):
    """The deploy lock is held, so this push changed nothing on the server."""


@dataclass(frozen=True)
class DeployLock:
    """Metadata about an active deploy lock."""

    deployer: str
    started_at: str
    expires_at: str
    #: False when the lock file exists but could not be parsed (treated as held).
    readable: bool = True
    #: The local process that holds the lock and its start time (None when not recorded or
    #: malformed, e.g. a lock written by an older client), and a hash naming its computer.
    client_pid: int | None = None
    client_started: float | None = None
    client_host: str | None = None


@dataclass
class DeployResult:
    """Result returned by :func:`push_deploy`."""

    sync_result: SyncResult
    backup_result: BackupResult | None = None
    dbt_deps_run: bool = False
    dbt_compile_success: bool = False
    models_rebuilt: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False
    git_info: GitInfo | None = None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _notify(callback: Callable[[str, str], None] | None, step: str, status: str) -> None:
    """Call the progress callback if provided."""
    if callback is not None:
        callback(step, status)


def _get_deployer_identity() -> str:
    """Return a human-readable deployer identity string."""
    import getpass

    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    host = platform.node() or "unknown"
    return f"{user}@{host}"


def _client_host_id() -> str:
    """A short hash naming this computer (two computers can share ``user@hostname``)."""
    return hashlib.sha256(f"{uuid.getnode():012x}".encode()).hexdigest()[:16]


def _positive_number(value: Any, kind: type) -> Any:
    """*value* if it is a positive *kind* (int, or float which also accepts int), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float) if kind is float else int):
        return None
    return kind(value) if value > 0 else None


def _held_by_ended_local_push(lock: DeployLock) -> bool | None:
    """Whether the lock's holder is a push from this computer whose process has ended.

    None when the lock is not provably from this computer (another user or computer, or no
    process record); False when that process is still running or cannot be checked.
    """
    if (
        lock.deployer != _get_deployer_identity()
        or lock.client_host != _client_host_id()
        or lock.client_pid is None
        or lock.client_started is None
    ):
        return None
    from dango.utils.process import get_process_start_time, pid_alive

    if not pid_alive(lock.client_pid):
        return True
    started = get_process_start_time(lock.client_pid)
    # A different start time means the PID now belongs to another process.
    return started is not None and abs(started - lock.client_started) >= 1.0


def _check_existing_lock(ssh: SSHManager) -> DeployLock | None:
    """Read the deploy lock file from the remote server.

    Returns:
        ``DeployLock`` if a lock file exists, ``None`` otherwise.
    """
    result = ssh.exec_command(lock_cmds.read_cmd(DEPLOY_LOCK_PATH))
    if result.exit_code == lock_cmds.FOREIGN_LOCK_EXIT:
        # Something other than a root-owned lock directory is at the lock path: held.
        logger.warning("deploy_lock_foreign_entry", path=DEPLOY_LOCK_PATH)
        return DeployLock(deployer="unknown", started_at="", expires_at="", readable=False)
    if not result.success or not result.stdout.strip():
        return None

    try:
        data = json.loads(result.stdout.strip())
        if not isinstance(data, dict):
            raise ValueError("lock file is not a JSON object")
        host = data.get("client_host")
        return DeployLock(
            deployer=str(data.get("deployer", "unknown")),
            started_at=str(data.get("started_at", "")),
            expires_at=str(data.get("expires_at", "")),
            client_pid=_positive_number(data.get("client_pid"), int),
            client_started=_positive_number(data.get("client_started"), float),
            client_host=host if isinstance(host, str) else None,
        )
    except ValueError:  # includes json.JSONDecodeError
        # Fail safe: an unreadable lock file may belong to a running deploy.
        logger.warning("deploy_lock_unreadable", path=DEPLOY_LOCK_PATH)
        return DeployLock(deployer="unknown", started_at="", expires_at="", readable=False)


def _lock_file_age_seconds(ssh: SSHManager) -> float | None:
    """Age of the lock file by mtime, or ``None`` if it cannot be determined."""
    result = ssh.exec_command(f"echo $(( $(date +%s) - $(stat -c %Y {DEPLOY_LOCK_PATH}) ))")
    try:
        return float(result.stdout.strip()) if result.success else None
    except ValueError:
        return None


def _is_lock_expired(lock: DeployLock, file_age_seconds: float | None = None) -> bool:
    """Return True if the lock has passed its expiration time.

    A missing or unparseable expiry is not trusted: the lock then counts as expired only
    when the lock file's own age (``file_age_seconds``) exceeds the maximum lock lifetime.
    """
    stale_by_mtime = file_age_seconds is not None and file_age_seconds > LOCK_TIMEOUT_MINUTES * 60
    if not lock.expires_at:
        logger.warning("deploy_lock_expiry_missing")
        return stale_by_mtime
    try:
        expires_str = lock.expires_at
        # Python 3.10 fromisoformat does not parse timezone suffixes;
        # strip them and treat as UTC (we always write UTC timestamps).
        for suffix in ("+00:00", "Z"):
            if expires_str.endswith(suffix):
                expires_str = expires_str[: -len(suffix)]
                break
        expires = datetime.fromisoformat(expires_str).replace(tzinfo=timezone.utc)
        return datetime.now(tz=timezone.utc) > expires
    except (ValueError, TypeError):
        logger.warning("deploy_lock_expiry_unparseable", expires_at=lock.expires_at)
        return stale_by_mtime


def _acquire_lock(
    ssh: SSHManager,
    *,
    force: bool = False,
    lock_json_out: list[str] | None = None,
    notes: list[str] | None = None,
) -> DeployLock:
    """Acquire the deploy lock on the remote server.

    Creates the lock with ``mkdir`` (atomic, never follows a link) so that
    two concurrent ``dango remote push`` invocations cannot both succeed.

    Args:
        ssh: Connected SSHManager.
        force: Override any existing lock.
        lock_json_out: Receives the lock file content before it is written, so the caller
            can remove the file if it is interrupted before it holds the returned lock.
        notes: Receives a line when the lock of an ended push from this computer is taken over.

    A lock held by a push from this same computer whose process has ended (its client died)
    is taken over without *force*; one whose process still runs is refused.

    Returns:
        The newly created :class:`DeployLock`.

    Raises:
        DeployLockHeldError: If a valid lock exists and *force* is False.
        CloudProvisioningError: If another deployer grabbed the lock concurrently.
    """
    existing = _check_existing_lock(ssh)
    if existing is not None:
        if not force and not existing.readable:
            raise DeployLockHeldError(
                f"Deploy lock {DEPLOY_LOCK_PATH} is unreadable or was not created by this "
                "Dango (corrupt, or left by an older version), so another deploy may be running. "
                "Use --force to override, or remove it on the server."
            )
        if not force and not _is_lock_expired(existing, _lock_file_age_seconds(ssh)):
            held = f"Deploy lock held by {existing.deployer} (started {existing.started_at})"
            ended = _held_by_ended_local_push(existing)
            if ended is False:
                raise DeployLockHeldError(
                    f"{held}: a push from this computer is still running "
                    f"(process {existing.client_pid}). Wait for it to finish."
                )
            if ended is None:
                expiry = (
                    f"at {existing.expires_at}"
                    if existing.expires_at
                    else "30 minutes after it started"
                )
                raise DeployLockHeldError(
                    f"{held}. Another push may be running. If it was interrupted, "
                    "`dango remote status` shows whether the site is stopped, and the lock "
                    f"expires {expiry}. Use --force to override if no push is running."
                )
            if step_running_outside_web(ssh):
                raise DeployLockHeldError(
                    f"{held}: that push from this computer has ended, but a Dango step is still "
                    "running on the server (for example its dbt run, or a scheduled backup). "
                    "Try again when it has finished; `dango remote status` shows the server."
                )
            if notes is not None:
                notes.append(
                    "An earlier push from this computer did not finish (its process has "
                    "ended); this push took over its deploy lock."
                )
        # Remove stale or force-overridden lock before creating new one
        ssh.exec_command(lock_cmds.remove_cmd(DEPLOY_LOCK_PATH))  # cleanup: silent OK

    now = datetime.now(tz=timezone.utc)
    expires = now + timedelta(minutes=LOCK_TIMEOUT_MINUTES)

    lock = DeployLock(
        deployer=_get_deployer_identity(),
        started_at=now.isoformat(),
        expires_at=expires.isoformat(),
    )
    from dango.utils.process import get_process_start_time

    lock_json = json.dumps(
        {
            "deployer": lock.deployer,
            "started_at": lock.started_at,
            "expires_at": lock.expires_at,
            # lets a later push from this computer tell a dead holder from a running one
            "client_pid": os.getpid(),
            "client_started": get_process_start_time(os.getpid()),
            "client_host": _client_host_id(),
        }
    )

    result = ssh.exec_command(f"mkdir -p {Path(DEPLOY_LOCK_PATH).parent}")
    if result.exit_code != 0:
        logger.warning(
            "mkdir_failed", path=str(Path(DEPLOY_LOCK_PATH).parent), stderr=result.stderr
        )
    # Atomic creation: mkdir fails if anything exists at the lock path, so a concurrent
    # deployer (or an entry the service user planted) cannot be overwritten or written through.
    if lock_json_out is not None:
        lock_json_out.append(lock_json)
    result = ssh.exec_command(lock_cmds.create_cmd(DEPLOY_LOCK_PATH, lock_json))
    if not result.success:
        raise CloudProvisioningError(
            "Failed to acquire deploy lock — another deployment may have "
            "started concurrently. Use --force to override."
        )

    return lock


def _release_lock(ssh: SSHManager) -> None:
    """Remove the deploy lock file from the remote server."""
    ssh.exec_command(lock_cmds.remove_cmd(DEPLOY_LOCK_PATH))  # cleanup: silent OK


def _release_lock_if_ours(ssh: SSHManager, lock_json: str) -> None:
    """Remove the lock file only if it still holds *lock_json* (never another deployer's)."""
    ssh.exec_command(lock_cmds.remove_if_ours_cmd(DEPLOY_LOCK_PATH, lock_json))


def _stop_web_service(ssh: SSHManager) -> None:
    """Stop the dango-web systemd service."""
    result = ssh.exec_command("systemctl stop dango-web", timeout=190)
    if result.exit_code != 0:
        logger.warning("service_stop_failed", service="dango-web", stderr=result.stderr)


def _start_web_service(ssh: SSHManager) -> None:
    """Start the dango-web systemd service."""
    result = ssh.exec_command("systemctl start dango-web", timeout=60)
    if result.exit_code != 0:
        logger.warning("service_start_failed", service="dango-web", stderr=result.stderr)


def _start_all_services(
    ssh: SSHManager,
    *,
    rebuild_docker: bool = False,
    render: bool = False,
    warnings: list[str] | None = None,
) -> None:
    """Start dango-web (systemd), which starts Docker services via DockerManager.

    Docker services (Metabase, dbt-docs) are started by the dango-web lifespan
    via DockerManager, which sets COMPOSE_PROJECT_NAME.  Do NOT run
    ``docker compose up`` directly — that creates duplicate containers.

    Args:
        ssh: Connected SSHManager.
        rebuild_docker: If True, force Docker image rebuild on next service start
            by removing the existing image before restarting the service.
        render: If True, re-render the compose file first (with the compose helper in use;
            dango-web renders it itself on start, but image removal needs the new file).
        warnings: Collects problems with the helper steps (never raises for them).
    """
    from dango.platform.cloud import compose_migrate as cm
    from dango.platform.cloud.backup import helper_branch_active, root_helper_timeout

    sink = warnings if warnings is not None else []
    helper = (rebuild_docker or render) and helper_branch_active(ssh)
    if helper:
        rendered = ssh.exec_command(
            f"bash -c {shlex.quote(cm.render_script())}", timeout=cm.RENDER_TIMEOUT
        )
        if not rendered.success:
            sink.append(
                "The server compose file could not be re-rendered "
                f"({(rendered.stderr or rendered.stdout).strip()}); Docker keeps the previous one."
            )
    if rebuild_docker:
        from dango.platform.cloud.backup import get_remote_compose_project_name

        compose_project = get_remote_compose_project_name(ssh, REMOTE_PROJECT_DIR)
        # Remove existing images so DockerManager rebuilds them on startup. The variable is passed
        # through `env` *after* sudo so sudo's env_reset cannot drop it.
        legacy = (
            f"cd {REMOTE_PROJECT_DIR} && sudo -u dango env COMPOSE_PROJECT_NAME={compose_project} "
            "docker compose down --rmi local 2>/dev/null || true"
        )
        removed = ssh.exec_command(
            ch.server_compose_cmd("down-rmi", legacy=legacy),
            timeout=root_helper_timeout("down-rmi") if helper else 120,
        )
        if helper and not removed.success:
            sink.append(
                "The old Docker images could not be removed through the compose helper "
                f"(exit {removed.exit_code}); Metabase is rebuilt on a later start."
            )
    result = ssh.exec_command("systemctl restart dango-web", timeout=190)
    if result.exit_code != 0:
        logger.warning("service_start_failed", service="dango-web", stderr=result.stderr)


_NO_CREDENTIAL_TYPES = frozenset({"csv", "local_files", "dlt_native", "filesystem"})


def _validate_remote_sources(ssh: SSHManager) -> list[str]:
    """Validate that remote sources have corresponding credentials.

    Parses ``.dango/sources.yml`` on the remote and checks that
    ``.dlt/secrets.toml`` has section headers for each source type.

    Returns:
        List of error messages.  Empty list means all sources are valid.
    """
    errors: list[str] = []

    # Read sources.yml
    try:
        sources_text = read_project_file(ssh, f"{REMOTE_PROJECT_DIR}/.dango/sources.yml")
        if not sources_text.strip():
            return errors  # No sources configured — nothing to validate

        # Read secrets.toml
        secrets_content = read_project_file(ssh, f"{REMOTE_PROJECT_DIR}/.dlt/secrets.toml")
    except CloudProvisioningError as exc:
        # An unreadable file is reported but never fails the deploy.
        return [f"Could not validate sources: {exc}"]

    # Parse source names from sources.yml (look for name: fields)
    try:
        import yaml

        sources_data: dict[str, Any] = yaml.safe_load(sources_text) or {}
    except Exception:
        # If YAML parsing fails, skip validation
        return errors

    sources = sources_data.get("sources", [])
    if not isinstance(sources, list):
        return errors

    for source in sources:
        if not isinstance(source, dict):
            continue
        name = source.get("name", "")
        source_type = source.get("type", "")
        if not name:
            continue
        if not source_type:
            logger.warning("source_missing_type", source_name=name)
            continue
        if source_type in _NO_CREDENTIAL_TYPES:
            continue
        # Check for TOML section header by source type (credentials are keyed by type)
        pattern = rf"^\[sources\.{re.escape(source_type)}\]"
        if not re.search(pattern, secrets_content, re.MULTILINE):
            errors.append(f"Source '{name}' has no credentials in .dlt/secrets.toml on the server")

    return errors


def _validate_model_names(names: list[str]) -> None:
    """Validate that model names are safe for shell interpolation.

    Raises:
        CloudProvisioningError: If any name contains characters outside
            ``[a-zA-Z0-9_]``.
    """
    for name in names:
        if not _SAFE_DBT_NAME.fullmatch(name):
            raise CloudProvisioningError(
                f"Invalid model name for remote execution: {name!r}. "
                "Model names must contain only alphanumeric characters and underscores."
            )


def _run_remote_dbt(
    ssh: SSHManager,
    subcommand: str,
    extra_args: str = "",
    guard: ServiceGuard | None = None,
) -> Any:
    """Run a dbt command on the remote server as the ``dango`` user.

    With *guard*, the check for a site restart runs in the same server command, and a
    restart raises ``ServiceGuardFiredError`` before dbt runs.

    Returns:
        ``CommandResult`` from the SSH command.
    """
    # cd to project dir first — SSH session starts in /root/ which dango can't access.
    # dbt resolves paths (incl. CWD) before processing --project-dir.
    cmd = (
        f"cd {DBT_PROJECT_DIR} &&"
        f" sudo -u dango -H {VENV_BIN}/dbt {subcommand}"
        f" --project-dir {DBT_PROJECT_DIR}"
        f" --profiles-dir {DBT_PROJECT_DIR}"
    )
    if extra_args:
        cmd = f"{cmd} {extra_args}"
    if guard is None:
        return ssh.exec_command(cmd, timeout=600)
    result = ssh.exec_command(guard.guarded(cmd), timeout=600)
    if fired_in(result):
        raise ServiceGuardFiredError
    return result


# ---------------------------------------------------------------------------
# Deploy journal helper
# ---------------------------------------------------------------------------


def _write_deploy_journal(
    ssh: SSHManager,
    local_project_root: Path,
    git_info: GitInfo | None,
    *,
    sync_result: Any,
    deploy_succeeded: bool,
    deploy_error: str | None,
    duration_seconds: float,
) -> None:
    """Write deployment record to local and remote journals (never-fail)."""
    from dango.platform.cloud.deploy_journal import (
        DeploymentRecord,
        write_local_journal,
        write_remote_journal,
    )

    try:
        import dango

        dango_version = dango.__version__
    except Exception:  # noqa: BLE001
        dango_version = None

    record = DeploymentRecord(
        timestamp=datetime.now(tz=timezone.utc).isoformat(),
        deployer=_get_deployer_identity(),
        success=deploy_succeeded,
        git_commit=git_info.commit_sha if git_info else None,
        git_branch=git_info.branch if git_info else None,
        git_clean=git_info.is_clean if git_info else None,
        git_remote_url=git_info.remote_url if git_info else None,
        dango_version=dango_version,
        files_synced=list(sync_result.synced_files) if sync_result else [],
        models_changed=list(sync_result.changed_models) if sync_result else [],
        models_added=list(sync_result.added_models) if sync_result else [],
        models_removed=list(sync_result.removed_models) if sync_result else [],
        duration_seconds=duration_seconds,
        dry_run=False,
        error=deploy_error,
    )
    try:
        write_local_journal(local_project_root, record)
    except Exception:  # noqa: BLE001
        logger.debug("deploy_journal_local_write_failed", exc_info=True)
    try:
        write_remote_journal(ssh, record)
    except Exception:  # noqa: BLE001
        logger.debug("deploy_journal_remote_write_failed", exc_info=True)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def push_deploy(
    ssh: SSHManager,
    local_project_root: Path,
    remote_host: str,
    *,
    dry_run: bool = False,
    force: bool = False,
    allow_empty: bool = False,
    on_progress: Callable[[str, str], None] | None = None,
    git_info: GitInfo | None = None,
) -> DeployResult:
    """Execute full push deployment workflow.

    Syncs local project files to the remote server, runs dbt operations
    for changed models, and manages service lifecycle.

    Args:
        ssh: Connected SSHManager (as root).
        local_project_root: Path to the local Dango project root.
        remote_host: Hostname or IP for rsync transport.
        dry_run: If True, show what would change without applying.
        force: Override any existing deploy lock.
        allow_empty: Mirror an empty local directory over a non-empty server copy
            (default: refuse; ``rsync --delete`` would erase the server files).
        on_progress: Optional ``(step, status)`` callback for UI updates.
        git_info: Optional ``GitInfo`` from :func:`collect_git_info`.

    Returns:
        :class:`DeployResult` with deployment details.

    Raises:
        CloudProvisioningError: On lock conflict, dbt compile failure,
            dbt run failure, or other deployment errors.
    """
    from dango.platform.cloud.backup import create_backup
    from dango.platform.cloud.deploy_pending import (
        build_pending,
        clear_build_pending,
        mark_build_pending,
    )
    from dango.platform.cloud.file_sync import SyncResult, sync_project_files

    start_time = time.monotonic()
    warnings: list[str] = []
    backup_result: BackupResult | None = None
    dbt_deps_run = False
    dbt_compile_success = False
    force_rebuild = False
    models_rebuilt: list[str] = []
    sync_result = SyncResult(dry_run=dry_run)

    if dry_run:
        # --- Dry-run mode ---
        _notify(on_progress, "sync_files", "running")
        sync_result = sync_project_files(
            ssh,
            local_project_root,
            remote_host=remote_host,
            dry_run=True,
            allow_empty=allow_empty,
            on_progress=on_progress,
        )
        _notify(on_progress, "sync_files", "done")

        return DeployResult(
            sync_result=sync_result,
            backup_result=None,
            dbt_deps_run=sync_result.packages_changed,
            dbt_compile_success=False,
            models_rebuilt=[],
            duration_seconds=round(time.monotonic() - start_time, 1),
            warnings=warnings,
            dry_run=True,
            git_info=git_info,
        )

    # --- Full deploy ---
    lock: DeployLock | None = None
    guard: ServiceGuard | None = None
    attempted_lock_json: list[str] = []
    services_stopped = False
    deploy_succeeded = False
    deploy_error: str | None = None

    try:
        try:
            # Step 1: Acquire deploy lock
            _notify(on_progress, "acquire_lock", "running")
            lock = _acquire_lock(
                ssh, force=force, lock_json_out=attempted_lock_json, notes=warnings
            )
            _notify(on_progress, "acquire_lock", "done")

            # An older client does not know the compose helper: say so before it changes anything.
            from dango.platform.cloud.compose_migrate import client_version_notice
            from dango.platform.cloud.server_status import local_client_version

            if notice := client_version_notice(ssh, local_client_version()):
                warnings.append(notice)

            # From here the services are stopped: if this client dies, the guard starts them
            # again on the server.  Completed steps (this push's and its backup's) re-arm it.
            guard = ServiceGuard(ssh, warnings)
            guard.arm()
            on_progress = guard.watch(on_progress)

            # Step 2: Stop dango-web BEFORE backup (DuckDB single-writer).
            # Backup will also stop services (web already stopped = noop,
            # Metabase stopped for consistent H2 backup).  With
            # restart_services=False, services remain stopped throughout
            # the entire sync + dbt workflow.
            _notify(on_progress, "stop_web", "running")
            services_stopped = True  # set first: an interruption inside the stop must restart
            _stop_web_service(ssh)
            _notify(on_progress, "stop_web", "done")

            # Step 3: Pre-deploy backup (services stay down after backup)
            _notify(on_progress, "create_backup", "running")
            backup_result = create_backup(
                ssh,
                backup_type="pre-deploy",
                restart_services=False,
                on_progress=on_progress,
                git_commit=git_info.commit_sha if git_info else None,
                git_branch=git_info.branch if git_info else None,
            )
            if backup_result.warnings:
                warnings.extend(backup_result.warnings)
            _notify(on_progress, "create_backup", "done")

            # Step 4: Sync files.  Once files are copied a retry sees no difference, so
            # record that the build is outstanding first; it is cleared only on success.
            force_rebuild = build_pending(ssh)
            mark_build_pending(ssh)
            if force_rebuild:
                warnings.append(
                    "An earlier push did not finish building: running dbt deps and a full "
                    "dbt run now."
                )
            _notify(on_progress, "sync_files", "running")
            sync_result = sync_project_files(
                ssh,
                local_project_root,
                remote_host=remote_host,
                allow_empty=allow_empty,
                on_progress=on_progress,
            )
            _notify(on_progress, "sync_files", "done")

            # Step 5: Fix file ownership
            _notify(on_progress, "fix_ownership", "running")
            chown_result = ssh.exec_command(
                f"chown -R dango:dango {REMOTE_PROJECT_DIR}", timeout=60
            )
            if chown_result.exit_code != 0:
                logger.warning("chown_failed", path=REMOTE_PROJECT_DIR, stderr=chown_result.stderr)
            # The sync can recreate protected paths (.dango, .dlt, data): services are stopped,
            # so put the runner users' denials back before anything starts again.
            from dango.platform.cloud import runner_reapply

            runner_reapply.reapply(ssh, warnings)
            _notify(on_progress, "fix_ownership", "done")

            # Step 5b/5c: Install requirements.txt and scripts/requirements.txt as root
            # into the root-owned venv, from the pushed local files (never the server
            # copies, which the dango user can change). Runs every deploy.
            from dango.platform.cloud import runtime_ownership as ro
            from dango.platform.cloud.pushed_requirements import install_pushed_requirements

            _notify(on_progress, "install_deps", "running")
            if ro.venv_is_untrusted(ssh):  # never run that venv's pip as root
                warnings.append(
                    "Requirements not installed: the server venv can be written by a non-root "
                    "user. Run `dango remote upgrade` first (it rebuilds the venv), then push."
                )
            else:
                install_pushed_requirements(ssh, local_project_root, f"{VENV_BIN}/pip", warnings)
            _notify(on_progress, "install_deps", "done")

            # Step 6: Validate sources
            _notify(on_progress, "validate_sources", "running")
            source_errors = _validate_remote_sources(ssh)
            if source_errors:
                for err in source_errors:
                    warnings.append(err)
            _notify(on_progress, "validate_sources", "done")

            # Step 7: dbt deps (if packages.yml changed)
            deps_failed = False
            if sync_result.packages_changed or force_rebuild:
                _notify(on_progress, "dbt_deps", "running")
                deps_result = _run_remote_dbt(ssh, "deps")
                dbt_deps_run = True
                if not deps_result.success:
                    deps_failed = True
                    warnings.append(
                        f"dbt deps failed: {deps_result.stderr.strip() or deps_result.stdout.strip()}"
                    )
                _notify(on_progress, "dbt_deps", "done")

            # Step 8: dbt compile
            _notify(on_progress, "dbt_compile", "running")
            compile_result = _run_remote_dbt(ssh, "compile")
            if not compile_result.success:
                raise CloudProvisioningError(
                    f"dbt compile failed: {compile_result.stderr.strip() or compile_result.stdout.strip()}"
                )
            dbt_compile_success = True
            _notify(on_progress, "dbt_compile", "done")

            # Step 9: dbt run
            # If macros changed, any model could be affected → full rebuild.
            # If only models changed, selective rebuild by name.
            all_changed = sync_result.added_models + sync_result.changed_models
            if sync_result.has_macro_changes or force_rebuild:
                _notify(on_progress, "dbt_run", "running")
                run_result = _run_remote_dbt(ssh, "run", guard=guard)
                if run_result.success:
                    models_rebuilt = [
                        "(full rebuild — macros changed)"
                        if sync_result.has_macro_changes
                        else "(full rebuild — an earlier push did not finish)"
                    ]
                else:
                    raise CloudProvisioningError(
                        f"dbt run failed: {run_result.stderr.strip() or run_result.stdout.strip()}"
                    )
                _notify(on_progress, "dbt_run", "done")
            elif all_changed:
                _validate_model_names(all_changed)
                _notify(on_progress, "dbt_run", "running")
                select_arg = " ".join(all_changed)
                run_result = _run_remote_dbt(ssh, "run", f"--select {select_arg}", guard=guard)
                if run_result.success:
                    models_rebuilt = list(all_changed)
                else:
                    raise CloudProvisioningError(
                        f"dbt run failed for models [{select_arg}]: "
                        f"{run_result.stderr.strip() or run_result.stdout.strip()}"
                    )
                _notify(on_progress, "dbt_run", "done")

            if deps_failed:
                warnings.append(
                    "The build is still marked pending (dbt deps failed): the next push "
                    "repeats dbt deps and a full dbt run."
                )
            elif not clear_build_pending(ssh):
                warnings.append(
                    "Could not clear the pending-build marker; the next push runs a full build."
                )
            deploy_succeeded = True

        except Exception as exc:
            deploy_error = str(exc)
            raise
        except BaseException:
            deploy_error = "Deploy interrupted"
            raise

        finally:
            # Always restart all services and release lock; a failing progress
            # callback or restart must not leave the lock behind.
            try:
                if services_stopped:
                    try:
                        _notify(on_progress, "start_services", "running")
                    finally:
                        docker_files_changed = bool(set(sync_result.synced_files) & _DOCKER_FILES)
                        _start_all_services(
                            ssh,
                            rebuild_docker=docker_files_changed,
                            render=_render_needed(sync_result.synced_files),
                            warnings=warnings,
                        )
                        if guard is not None:
                            guard.disarm()
                    _notify(on_progress, "start_services", "done")
                elif guard is not None:
                    guard.disarm()  # ended before anything was stopped
            finally:
                if lock is not None:
                    _release_lock(ssh)
                elif attempted_lock_json:
                    # Interrupted around the acquire: remove the file if it is ours.
                    with contextlib.suppress(Exception):
                        _release_lock_if_ours(ssh, attempted_lock_json[0])

    finally:
        # Write deployment journal (never-fail)
        if not dry_run:
            try:
                _write_deploy_journal(
                    ssh,
                    local_project_root,
                    git_info,
                    sync_result=sync_result,
                    deploy_succeeded=deploy_succeeded,
                    deploy_error=deploy_error,
                    duration_seconds=round(time.monotonic() - start_time, 1),
                )
            except Exception:  # noqa: BLE001
                logger.debug("deploy_journal_write_failed", exc_info=True)

    return DeployResult(
        sync_result=sync_result,
        backup_result=backup_result,
        dbt_deps_run=dbt_deps_run,
        dbt_compile_success=dbt_compile_success,
        models_rebuilt=models_rebuilt,
        duration_seconds=round(time.monotonic() - start_time, 1),
        warnings=warnings,
        dry_run=False,
        git_info=git_info,
    )
