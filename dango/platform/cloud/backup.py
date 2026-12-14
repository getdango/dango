"""dango/platform/cloud/backup.py

SSH-based backup and rollback for Dango cloud deployments.

Creates pre-deploy snapshots of all project data on the remote server.
Services are stopped during backup to guarantee consistency.
All functions require an already-connected ``SSHManager`` (as root).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import stat
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from dango.exceptions import CloudProvisioningError
from dango.logging import get_logger
from dango.platform.cloud.backup_destination import CLOUD_CONFIG_FILE, server_secret_names
from dango.platform.cloud.backup_restore import (
    AS_SERVICE_USER,
    AUTH_CONFIG_FILE,
    AUTH_CONFIG_MAX_BYTES,
    AUTH_CONFIG_OVERSIZED_WARNING,
    AUTH_CONFIG_SKIPPED_WARNING,
    RESTORE_PRIVATE_ROOT,
    SANITIZED_METABASE_NAME,
    SERVICE_USER,
    WAREHOUSE_FILE,
    auth_config_keeps_auth_on,
    backup_dir_cmd,
    backup_file_cmd,
    clear_metabase_lock_state_cmd,
    copy_file_cmd,
    extract_checked_archive,
    hand_staging_to_service_user_cmd,
    private_dir_cmd,
    prune_backup_staging_cmd,
    restore_backup_dir_cmd,
    restore_file_cmd,
    restore_volume_file_cmd,
    skipped_from_output,
    skipped_warning,
    wal_sidecar_names,
)
from dango.platform.cloud.backup_restore_checks import METABASE_VOLUME_MISSING, staged_h2_command
from dango.platform.cloud.compose_helper import (
    CALLER_MARGIN,
    MARKER_TEST,
    ROOT_LOCK_WAIT,
    VERB_BUDGET,
    server_compose_cmd,
)
from dango.platform.cloud.restore_pipeline_state import (
    DUPLICATE_ROWS_WARNING,
    SYNCS_REFUSED_NOTE,
    clear_restore_marker_cmd,
    earlier_marker,
    marker_left_warning,
    marker_write_failed,
    pipeline_state_moved_cmd,
    put_back_pipeline_state_cmd,
    restore_marker_cmd,
    rollback_advice,
    rollback_target,
    set_aside_pipeline_state_cmd,
)
from dango.platform.cloud.restore_rename import KEPT_MARKER, leftover_check_cmd
from dango.platform.cloud.restore_source_locks import hold_over_ssh
from dango.platform.cloud.runtime_ownership import ROOT_PYTHON
from dango.platform.cloud.service_guard import ServiceGuard, ServiceGuardFiredError, fired_in
from dango.platform.cloud.ssh_streams import keepalive
from dango.platform.compose_exec import EXIT_BUSY
from dango.platform.docker import _legacy_path_hash
from dango.utils.link_safe_read import read_text_refusing_links

_logger = get_logger(__name__)

if TYPE_CHECKING:
    from dango.platform.cloud.ssh import SSHManager

PROJECT_DIR = "/srv/dango/project"
BACKUP_DIR = "/srv/dango/backups/deploy"
VENV_PYTHON = "/srv/dango/venv/bin/python"
#: The same interpreter as the service user, for work on files that user owns.
SERVICE_PYTHON = f"cd / && runuser -u dango -- {VENV_PYTHON} -I"
MAX_LOCAL_BACKUPS = 1
#: Root-only parent of the generated per-restore upload, staging and scratch directories.
RESTORE_STAGING_ROOT = RESTORE_PRIVATE_ROOT
#: Name prefix of a restore's staging directory under RESTORE_STAGING_ROOT; the restart guard and
#: ``dango remote repair`` look for copies holding it (``service_guard.STAGING_PATTERN``).
RESTORE_STAGING_PREFIX = "dango-restore-staging"
#: Parent of the private (``mktemp -d``, 0700) per-backup staging directories.
BACKUP_STAGING_ROOT = "/tmp"
#: Seconds one wait for a copy the client stopped waiting for may take before the restart guard
#: is re-armed and the wait starts again (the wait itself has no limit).
COPY_WAIT_SECONDS = 30
#: Exit status of ``flock -w`` when the copy still holds staging.
_STILL_COPYING = 75
#: Shown when the compose helper reports that another Docker operation holds its lock.
DOCKER_BUSY_MESSAGE = (
    "Another Docker operation is in progress on the server; wait a few minutes and retry."
)


class ComposeStopError(CloudProvisioningError):
    """Metabase could not be stopped through the helper; the services are running again."""


class DockerBusyError(ComposeStopError):
    """The compose helper was busy; the services were left (or put back) running."""


def root_helper_timeout(verb: str) -> int:
    """SSH timeout for a root-side helper call: lock wait + verb budget + margin."""
    return ROOT_LOCK_WAIT + VERB_BUDGET[verb] + CALLER_MARGIN


# A project id is uuid4().hex; only the first 8 characters become the compose project name,
# and that name is interpolated into remote shell commands, so its shape is enforced here.
_COMPOSE_ID_PREFIX_RE = re.compile(r"[a-f0-9]{8}")


def get_remote_compose_project_name(ssh: SSHManager, project_dir: str = PROJECT_DIR) -> str:
    """Return the Docker Compose project name for ``project_dir`` on the
    connected remote server.

    1.0.8-Q9: the server's real compose project name comes from its own
    persisted ``project.id`` (read here via SSH, since the remote id isn't
    knowable from the local machine — a module-level constant computed at
    import time, as this used to be, can't see it and silently goes stale
    the moment a freshly-deployed project's real (random) id diverges from
    the legacy path hash of the literal string ``project_dir``).

    Falls back to the deterministic legacy path hash if project.yml can't
    be read remotely or has no persisted id yet — this matches what the
    server's own ``DockerManager`` migration would adopt if legacy
    containers already exist there, and is a safe, non-random default even
    when they don't, since this is a read-only diagnostic/lifecycle helper,
    not the authoritative migration decision (that only ever happens inside
    ``DockerManager.start_services()``/``stop_services()`` on the server
    itself, via ``dango serve``).
    """
    try:
        from dango.platform.cloud.project_files import read_project_file

        text = read_project_file(ssh, f"{project_dir}/.dango/project.yml")
        if text.strip():
            import yaml

            data = yaml.safe_load(text) or {}
            project_id = data.get("project", {}).get("id")
            if isinstance(project_id, str) and project_id:
                prefix = project_id[:8]
                if _COMPOSE_ID_PREFIX_RE.fullmatch(prefix):
                    return f"dango-{prefix}"
                _logger.warning("remote_project_id_rejected", project_dir=project_dir)
    except Exception as exc:  # noqa: BLE001
        _logger.warning(
            "remote_project_id_unreadable_using_legacy_hash",
            project_dir=project_dir,
            error_type=type(exc).__name__,
        )
    return f"dango-{_legacy_path_hash(project_dir)}"


#: Files to back up, relative to PROJECT_DIR.
#: NOTE: See also file_sync.py SYNC_CONFIG_FILES/SYNC_DBT_DIRS/SYNC_EXTRA_DIRS
#: for what gets synced to remote. Backup includes additional server-only files
#: (dbt/profiles.yml) that are never synced.  The warehouse is backed up with the
#: ``data`` directory.
#: Secrets (.env, .dlt/secrets.toml) are excluded by default; opt in via
#: ``include_secrets=True`` in cloud.yml backup config or create_backup().
BACKUP_FILES = [
    ".dango/auth.db",
    ".dango/auth.yml",
    ".dango/dango.db",
    ".dango/scheduler.db",
    ".dango/project.yml",
    ".dango/sources.yml",
    ".dango/schedules.yml",
    ".dango/monitors.yml",
    ".dango/scripts.yml",
    ".dango/pii-overrides.yml",
    ".dango/logs/audit.jsonl",
    ".dango/logs/activity.jsonl",
    "dbt/profiles.yml",
    "dbt/dbt_project.yml",
    "dbt/packages.yml",
]

METABASE_CONFIG_FILE = ".dango/metabase.yml"

#: Directories to back up (recursively), relative to PROJECT_DIR.  Only regular
#: files and directories are copied; WAL and temporary files are left out
#: (``BACKUP_EXCLUDES``).
BACKUP_DIRS = [
    "data",
    "notebooks",
    "scripts",
    "dbt/models",
    "dbt/macros",
    "dbt/seeds",
    "custom_sources",
]

#: Databases in a backup.  Each is checkpointed before the copy, and a restore
#: clears its live WAL sidecars first (whichever list carries the file).
DATABASE_FILES = (
    "data/warehouse.duckdb",
    ".dango/auth.db",
    ".dango/dango.db",
    ".dango/scheduler.db",
)

#: Project paths deliberately left out of backups, with the reason.  Every path a
#: project can contain is either backed up or listed here (tests enforce it).
EXCLUDED_PATHS: dict[str, str] = {
    ".dango/backups": "backups themselves (would nest archives)",
    CLOUD_CONFIG_FILE: (
        "local deployment state (droplet, firewall and key ids); a restore would overwrite the "
        "laptop's copy"
    ),
    ".dango/cloud_key": "per-machine deploy credential",
    ".dango/credentials": "per-machine credentials",
    ".dango/secrets": "per-machine secrets",
    ".dango/ssh": "per-machine SSH keys",
    ".dango/known_hosts": "per-machine SSH host keys",
    ".dango/state": (
        "runtime state (locks, deploy state), rebuilt on start; also the possible-duplicates "
        "warnings, which are not rebuilt: a restore does not bring them back"
    ),
    ".dango/history": "sync history, rebuilt by later syncs",
    ".dango/dbt_model_status.json": "runtime status, rebuilt by the next dbt run",
    ".dango/logs/scripts": "script run logs",
    ".dango/metabase_telemetry_state": "runtime telemetry state",
    ".dango/telemetry.json": "per-machine telemetry state",
    ".dango/routing.json": "local nginx routing",
    ".dango/web.pid": "runtime process id",
    ".dango/dev": "local dev-branch builds",
    ".dango/snapshots": "local notebook snapshots, recreated on demand",
    ".dlt/pipelines": "dlt load packages (copies of loaded rows); restoring a warehouse moves the live copy aside (it is not rebuilt from the warehouse)",
    ".dlt/config.toml": "generated by dango init",
    ".gitignore": "repository file, kept in git",
    ".pre-commit-config.yaml": "repository file, kept in git",
    "AGENTS.md": "generated by dango init",
    "CLAUDE.md": "generated by dango init",
    "COMPATIBILITY.md": "generated by dango init",
    "README.md": "generated by dango init",
    "SCALABILITY.md": "generated by dango init",
    "Dockerfile.metabase": "pushed by dango remote push",
    "docker-compose.yml": "regenerated from project.yml on start",
    "entrypoint.sh": "pushed by dango remote push",
    "requirements.txt": "pushed by dango remote push",
    "metabase": (
        "dashboard exports pushed by dango remote push; Metabase's own data is backed up "
        "from its volume under the archive's metabase/ directory"
    ),
    "metabase-plugins": "Metabase driver, pushed by dango remote push",
    "dbt/.user.yml": "dbt per-user id",
    "dbt/analyses": "kept in git (not synced to the server)",
    "dbt/tests": "kept in git (not synced to the server)",
    "dbt/snapshots": "kept in git (not synced to the server)",
    "dbt/dbt_packages": "installed by dbt deps",
    "dbt/logs": "dbt logs",
    "dbt/target": "dbt build output",
}

#: Secrets files excluded from backup by default.  Added dynamically when
#: ``include_secrets=True`` is passed to :func:`create_backup` or set in
#: the ``backup:`` section of cloud.yml.
SECRET_FILES = [
    ".dlt/secrets.toml",
    ".env",
]


def _yaml_error_place(exc: yaml.YAMLError) -> str:
    """Where a YAML error is, never its text: PyYAML quotes the offending line, which can hold a
    password."""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    if mark is None:
        return "not valid YAML"
    return f"not valid YAML at line {mark.line + 1}, column {mark.column + 1}"


def _sanitized_metabase_yaml_text(raw_config: str) -> str:
    """Return password-free Metabase metadata from YAML text.

    Backups intentionally retain URLs, database IDs, and other non-secret
    configuration, but never the Metabase administrator password.  Treat an
    invalid YAML document or non-mapping document as unsafe rather than
    guessing how to preserve it.
    """
    try:
        config = yaml.safe_load(raw_config)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid Metabase config: {_yaml_error_place(exc)}") from None
    if not isinstance(config, dict):
        raise ValueError("invalid Metabase config: expected a YAML mapping")

    sanitized = dict(config)
    admin = sanitized.get("admin")
    if isinstance(admin, dict):
        sanitized_admin = dict(admin)
        sanitized_admin.pop("password", None)
        sanitized["admin"] = sanitized_admin
    return yaml.safe_dump(sanitized, sort_keys=False)


#: Upper bound for a Metabase metadata file; anything larger is not ours.
METABASE_CONFIG_MAX_BYTES = 1024 * 1024


def _read_config_windows(source: Path) -> str:
    """:func:`_read_config_nofollow` where there is no ``O_NOFOLLOW`` or ``dir_fd``."""
    try:
        return read_text_refusing_links(source, METABASE_CONFIG_MAX_BYTES)
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid Metabase config: {exc}") from exc


def _read_config_nofollow(source: Path) -> str:
    """Read *source* without following a link at its name or in its directory.

    Root reads files in a tree the service user controls, so neither the file
    nor its parent directory may be a link, and the file must be a modest regular
    file.  Raises ``ValueError`` otherwise.  ``dango upgrade`` and the local restore also run
    this on Windows.
    """
    if sys.platform == "win32":
        return _read_config_windows(source)
    dir_fd = -1
    fd = -1
    try:
        dir_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fd = os.open(
            source.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY,
            dir_fd=dir_fd,
        )
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_size > METABASE_CONFIG_MAX_BYTES
        ):
            raise ValueError("invalid Metabase config: not a regular file of reasonable size")
        with os.fdopen(fd, encoding="utf-8") as handle:
            fd = -1
            return handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid Metabase config: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        if dir_fd >= 0:
            os.close(dir_fd)


def _sanitized_metabase_yaml(source: Path) -> str:
    """Return password-free Metabase metadata read from *source* (links refused)."""
    return _sanitized_metabase_yaml_text(_read_config_nofollow(source))


def _write_sanitized_metabase_yaml(source: Path, destination: Path) -> None:
    """Write password-free Metabase metadata from *source* to *destination*."""
    sanitized = _sanitized_metabase_yaml(source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(sanitized)


def _sanitize_remote_metabase_yaml(ssh: SSHManager, source: str, destination: str) -> str | None:
    """Sanitize remote Metabase metadata, returning a non-secret warning on error."""
    script = """
from pathlib import Path
import os
import stat
import sys
import yaml

source, destination = map(Path, sys.argv[1:3])
try:
    dir_fd = os.open(source.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fd = os.open(
        source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=dir_fd
    )
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1048576:
        raise ValueError("not a regular file of reasonable size")
    with os.fdopen(fd, encoding="utf-8") as handle:
        config = yaml.safe_load(handle.read())
    if not isinstance(config, dict):
        raise ValueError("expected a YAML mapping")
    sanitized = dict(config)
    admin = sanitized.get("admin")
    if isinstance(admin, dict):
        sanitized_admin = dict(admin)
        sanitized_admin.pop("password", None)
        sanitized["admin"] = sanitized_admin
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(yaml.safe_dump(sanitized, sort_keys=False))
except yaml.YAMLError as exc:
    # never the error's text: PyYAML quotes the offending line, which can hold a password
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
    print(f"{type(exc).__name__}: not valid YAML{where}", file=sys.stderr)
    raise SystemExit(1)
except (OSError, UnicodeDecodeError, ValueError) as exc:
    print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
    raise SystemExit(1)
"""
    command = (
        f"{ROOT_PYTHON} -c {shlex.quote(script)} {shlex.quote(source)} {shlex.quote(destination)}"
    )
    result = ssh.exec_command(command, timeout=30)
    if result.success:
        return None
    _logger.warning("metabase_backup_metadata_omitted")
    return "Metabase metadata omitted because its YAML could not be safely sanitized"


@dataclass(frozen=True)
class BackupManifest:
    """Metadata about a backup archive."""

    timestamp: str
    backup_type: str
    dango_version: str
    files: list[dict[str, Any]] = field(default_factory=list)
    total_size_bytes: int = 0
    git_commit: str | None = None
    git_branch: str | None = None
    #: Names (never values) of the server ``.env`` variables and ``secrets.toml`` keys.
    secret_names: list[str] = field(default_factory=list)
    secrets_included: bool = False


@dataclass
class BackupResult:
    """Result returned by :func:`create_backup`."""

    archive_path: str
    manifest_path: str
    manifest: BackupManifest
    duration_seconds: float
    warnings: list[str] = field(default_factory=list)


@dataclass
class RestoreResult:
    """Result returned by :func:`rollback`."""

    restored_from: str
    services_restarted: bool
    health_check_passed: bool
    duration_seconds: float
    warnings: list[str] = field(default_factory=list)


def _run_checked(ssh: SSHManager, command: str, *, step: str, timeout: int = 120) -> str:
    """Run *command* via SSH, raising ``CloudProvisioningError`` on failure."""
    result = ssh.exec_command(command, timeout=timeout)
    if not result.success:
        raise CloudProvisioningError(
            f"Backup step '{step}' failed (exit {result.exit_code}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout


def _run_guarded(
    ssh: SSHManager, guard: ServiceGuard, command: str, *, step: str, timeout: int
) -> None:
    """Run *command* only if the restart guard has not fired, checked in the same command."""
    result = ssh.exec_command(guard.guarded(command), timeout=timeout)
    if fired_in(result):
        raise ServiceGuardFiredError
    if not result.success:
        raise CloudProvisioningError(
            f"Backup step '{step}' failed (exit {result.exit_code}): "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )


def _restore_stopped(
    exc: ServiceGuardFiredError,
    safety_path: str | None,
    *,
    partly_applied: bool,
    syncs_refused: bool = False,
    latest: str | None = None,
) -> ServiceGuardFiredError:
    """The stop error of a restore, naming its safety backup (plain `rollback` never picks one).

    *syncs_refused*: it stopped after its unfinished-restore marker was written, which stays.
    *latest*: this run's own safety backup (see `restore_marker.rollback_advice`).
    """
    extra = exc.extra
    if safety_path:
        extra = f"{extra} {rollback_advice(safety_path, latest)}".strip()
    if syncs_refused:
        extra = f"{extra} {SYNCS_REFUSED_NOTE}".strip()
    return ServiceGuardFiredError(extra, partly_applied=partly_applied or exc.partly_applied)


class RestoreFailedError(CloudProvisioningError):
    """A restore failed after it began writing project files; the message says how to get back.

    The partly written state needs the safety backup's path (plain ``remote rollback`` never
    picks a safety backup) and, once the warehouse was replaced (its dlt state is moved aside just
    before), or when that cannot be known, the duplicate-rows warning.  *still_running*: the
    client stopped waiting for a server command that may still be running, so the site was left
    stopped (*guard_armed*: the restart guard will start it); *waited*: it waited for such a
    command to end before it started the site. *syncs_refused*: the restore's unfinished-restore
    marker stays on the server, so its syncs are refused until a restore completes.
    """

    def __init__(
        self,
        cause: BaseException,
        safety_path: str | None,
        *,
        duplicates: bool,
        partly_applied: bool = False,
        still_running: bool = False,
        waited: bool = False,
        guard_armed: bool = True,
        syncs_refused: bool = False,
        latest: str | None = None,
    ) -> None:
        self.safety_path = safety_path
        lead = str(cause).strip() or type(cause).__name__
        notes = [
            lead,
            "The restore stopped after it began writing project files"
            + (", so it is only partly applied." if partly_applied else "; some may be restored."),
        ]
        if safety_path:
            notes.append(rollback_advice(safety_path, latest))
        else:
            notes.append("No safety backup was made before this restore.")
        if still_running:
            repair = "`dango remote repair`, which refuses while that copy is still running"
            notes.append(
                "The connection stopped while the server was copying files, so the server may "
                "still be finishing that copy. The site was left stopped so that nothing writes "
                "beside it: "
                + (
                    "the server starts it again once the copy has ended (at least 10 minutes "
                    f"from now), or run {repair}."
                    if guard_armed
                    else f"run {repair}, once the copy has ended."
                )
            )
        elif waited:
            notes.append(
                "The connection stopped while the server was copying files; Dango waited for "
                "that copy to end before it started the site again."
            )
        if duplicates:
            notes.append(
                "The dlt sync state is moved aside when the warehouse is replaced. "
                f"{DUPLICATE_ROWS_WARNING}"
            )
        if syncs_refused:
            notes.append(SYNCS_REFUSED_NOTE)
        super().__init__(" ".join(notes))


def _state_moved(ssh: SSHManager, staging: str, stamp: str) -> bool:
    """True if a failed restore got past the warehouse's dlt state move (or that cannot be told)."""
    try:
        return ssh.exec_command(pipeline_state_moved_cmd(staging, PROJECT_DIR, stamp)).success
    except Exception:
        return True


def _notify(callback: Callable[[str, str], None] | None, step: str, status: str) -> None:
    """Call the progress callback if provided."""
    if callback is not None:
        callback(step, status)


def _check_disk_space(ssh: SSHManager, required_mb: int = 500) -> None:
    """Raise ``CloudProvisioningError`` if <*required_mb* MB free on /srv.

    Also logs a warning if disk usage exceeds 50%.
    """
    stdout = _run_checked(ssh, "df -m /srv/dango | tail -1", step="check_disk_space")
    parts = stdout.split()
    if len(parts) >= 5:
        try:
            available = int(parts[3])
        except ValueError:
            _logger.warning("disk_space_check_skipped", reason="unparseable df output")
            return
        if available < required_mb:
            raise CloudProvisioningError(
                f"Insufficient disk space: {available} MB available, "
                f"need at least {required_mb} MB for backup"
            )
        # Warn if disk usage exceeds 50% (column 5 is usage percentage)
        try:
            usage_pct_str = parts[4].rstrip("%")
            usage_pct = int(usage_pct_str)
            if usage_pct > 50:
                total_mb = int(parts[1]) if len(parts) >= 2 else 0
                _logger.warning(
                    "high_disk_usage",
                    usage_pct=usage_pct,
                    available_mb=available,
                    total_mb=total_mb,
                )
        except (ValueError, IndexError):  # noqa: BLE001
            # Best-effort: the usage warning is skipped if the df format is unexpected.
            _logger.warning("disk_usage_warning_skipped", reason="unparseable df output")


def helper_branch_active(ssh: SSHManager) -> bool:
    """True when the compose helper is installed and trusted (same test as the command wrapper)."""
    return ssh.exec_command(MARKER_TEST, timeout=15).success


def _stop_failure(code: int) -> ComposeStopError:
    if code == EXIT_BUSY:
        return DockerBusyError(DOCKER_BUSY_MESSAGE)
    return ComposeStopError(
        f"Metabase could not be stopped (compose helper exit {code}); the services were left running."
    )


def stop_services(ssh: SSHManager, on_first_stop: Callable[[], None] | None = None) -> None:
    """Stop dango-web and Metabase to ensure no concurrent writes.

    *on_first_stop* is called once the first Metabase stop has succeeded, before dango-web is
    stopped (``remote upgrade`` re-arms its guard there: each stop can wait for the helper lock).

    Best-effort — does not raise if services are already stopped.  With the compose
    helper, Metabase is stopped first (a busy or failed helper aborts with nothing
    stopped) and again after dango-web, which could have started it in between; any
    non-zero helper exit is a failure.
    """
    compose_project = get_remote_compose_project_name(ssh)
    compose_dir = f"{PROJECT_DIR}/docker-compose.yml"
    legacy_stop = (
        f"COMPOSE_PROJECT_NAME={compose_project} docker compose -f {compose_dir} "
        "stop metabase 2>/dev/null || true"
    )
    helper = helper_branch_active(ssh)
    first = ssh.exec_command(
        server_compose_cmd("stop", "metabase", legacy="true"),
        timeout=root_helper_timeout("stop") if helper else 60,
    )
    if first.exit_code != 0:
        if first.exit_code != EXIT_BUSY:
            start_services(ssh)  # a timed-out stop may have completed
        raise _stop_failure(first.exit_code)
    if on_first_stop is not None:
        on_first_stop()
    result = ssh.exec_command("systemctl stop dango-web", timeout=190)
    if result.exit_code != 0:
        _logger.warning("service_stop_failed", service="dango-web", stderr=result.stderr)
    result = ssh.exec_command(
        server_compose_cmd("stop", "metabase", legacy=legacy_stop),
        timeout=root_helper_timeout("stop") if helper else 120,
    )
    if result.exit_code != 0:
        if not helper:
            _logger.warning("service_stop_failed", service="metabase", stderr=result.stderr)
            return
        start_services(ssh)  # dango-web is already down: put everything back before aborting
        raise _stop_failure(result.exit_code)


def start_services(ssh: SSHManager) -> str | None:
    """Start Metabase then dango-web (reverse order of stop).

    With the compose helper dango-web is started first, whatever the helper does: its own
    start brings Metabase up, so a busy or failing helper never keeps the service down.
    Returns a message when Metabase was not started here.
    """
    compose_project = get_remote_compose_project_name(ssh)
    legacy_start = (
        f"COMPOSE_PROJECT_NAME={compose_project} docker compose -f {PROJECT_DIR}/docker-compose.yml "
        "start metabase 2>/dev/null || true"
    )
    helper = helper_branch_active(ssh)

    def _web() -> None:
        result = ssh.exec_command("systemctl start dango-web", timeout=60)
        if result.exit_code != 0:
            _logger.warning("service_start_failed", service="dango-web", stderr=result.stderr)

    if helper:
        _web()
    result = ssh.exec_command(
        server_compose_cmd("start", "metabase", legacy=legacy_start),
        timeout=root_helper_timeout("start") if helper else 120,
    )
    message: str | None = None
    if result.exit_code != 0:
        _logger.warning("service_start_failed", service="metabase", stderr=result.stderr)
        if helper:
            reason = (
                "another Docker operation was in progress"
                if result.exit_code == EXIT_BUSY
                else (f"the compose helper exited {result.exit_code}")
            )
            message = (
                f"Metabase was not started: {reason}. "
                "Run `dango-compose start metabase` on the server once it is free."
            )
    if not helper:
        _web()
    return message


def _checkpoint_duckdb(ssh: SSHManager) -> bool:
    """Run CHECKPOINT on DuckDB as the service user (it owns the file).  False if missing."""
    db_path = f"{PROJECT_DIR}/data/warehouse.duckdb"
    if not ssh.exec_command(f"test -f {db_path}").success:
        return False
    _run_checked(
        ssh,
        f"{SERVICE_PYTHON} -c \"import duckdb; c=duckdb.connect('{db_path}'); "
        f"c.execute('CHECKPOINT'); c.close()\"",
        step="checkpoint_duckdb",
        timeout=120,
    )
    return True


def _checkpoint_auth_db(ssh: SSHManager) -> bool:
    """Run WAL checkpoint on auth.db as the service user (it owns the file).  False if missing."""
    db_path = f"{PROJECT_DIR}/.dango/auth.db"
    if not ssh.exec_command(f"test -f {db_path}").success:
        return False
    _run_checked(
        ssh,
        f"{SERVICE_PYTHON} -c \"import sqlite3; c=sqlite3.connect('{db_path}'); "
        f"c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); c.close()\"",
        step="checkpoint_auth_db",
        timeout=30,
    )
    return True


def _checkpoint_sqlite(ssh: SSHManager, rel_path: str) -> str | None:
    """Fold the WAL of SQLite database *rel_path* into its file; returns a warning on failure.

    Used for the databases other than auth.db (which has its own step); a missing
    file needs no checkpoint and returns ``None``.
    """
    db_path = f"{PROJECT_DIR}/{rel_path}"
    if not ssh.exec_command(f"test -f {shlex.quote(db_path)}").success:
        return None
    script = (
        "import sqlite3, sys; c=sqlite3.connect(sys.argv[1]);"
        " c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); c.close()"
    )
    # As the service user: root opening the database could leave root-owned WAL files.
    result = ssh.exec_command(
        f"{SERVICE_PYTHON} -c {shlex.quote(script)} {shlex.quote(db_path)}",
        timeout=30,
    )
    if result.success:
        return None
    _logger.warning("checkpoint_failed", database=rel_path)
    return f"Could not checkpoint {rel_path}; its most recent writes may be missing from the backup"


def _get_metabase_volume_path(ssh: SSHManager) -> str | None:
    """Discover the host path of the project's Metabase H2 Docker volume."""
    compose_project = get_remote_compose_project_name(ssh)
    legacy = (
        f"docker volume inspect {compose_project}_metabase-data "
        "--format '{{.Mountpoint}}' 2>/dev/null"
    )
    command = server_compose_cmd("volume-path", legacy=legacy)
    if helper_branch_active(ssh):
        result = ssh.exec_command(command, timeout=root_helper_timeout("volume-path"))
    else:
        result = ssh.exec_command(command)
    return result.stdout.strip() if result.success and result.stdout.strip() else None


def _create_archive(
    ssh: SSHManager,
    timestamp: str,
    metabase_vol_path: str | None,
    backup_type: str,
    *,
    git_commit: str | None = None,
    git_branch: str | None = None,
    include_secrets: bool = False,
    warnings: list[str] | None = None,
) -> tuple[str, BackupManifest]:
    """Create a tar.gz archive in BACKUP_DIR.  Returns (archive_path, manifest).

    Root stages the copy in a fresh private directory and copies only regular files
    and directories: links and special files in the project are skipped with a
    warning, never followed.  The archive and manifest are created 0600 and never
    through an existing path; archive members keep their source modes.
    """
    archive_name = f"backup-{timestamp}"
    archive_path = f"{BACKUP_DIR}/{archive_name}.tar.gz"
    manifest_dest = f"{BACKUP_DIR}/{archive_name}.json"
    partial_path = f"{archive_path}.partial"
    private = ""
    manifest_written = committed = False

    try:
        _run_checked(ssh, f"mkdir -p {shlex.quote(BACKUP_DIR)}", step="create_staging")
        made = _run_checked(
            ssh,
            f"mktemp -d {shlex.quote(BACKUP_STAGING_ROOT + '/dango-backup.XXXXXXXX')}",
            step="create_staging",
        ).strip()
        if not made.startswith(BACKUP_STAGING_ROOT.rstrip("/") + "/dango-backup."):
            raise CloudProvisioningError(
                "Backup step 'create_staging' failed: no private directory"
            )
        private = made
        staging = f"{private}/{archive_name}"
        q_staging = shlex.quote(staging)
        _run_checked(ssh, f"mkdir {q_staging}", step="create_staging")

        # Build runtime file list — secrets excluded by default
        file_list = list(BACKUP_FILES)
        if include_secrets:
            file_list.extend(SECRET_FILES)

        # Sources absent on the server (e.g. no notebooks yet) are skipped; a failed
        # copy fails the step.  ``cp`` without ``-p``: no set-id bits, root owns copies.
        copy_cmds: list[str] = []
        for fpath in file_list:
            dest_dir = f"{staging}/{fpath.rsplit('/', 1)[0]}" if "/" in fpath else staging
            copy_cmds.append(backup_file_cmd(f"{PROJECT_DIR}/{fpath}", dest_dir, fpath))
        for dpath in BACKUP_DIRS:
            copy_cmds.append(backup_dir_cmd(f"{PROJECT_DIR}/{dpath}", f"{staging}/{dpath}", dpath))
        metabase_source = f"{PROJECT_DIR}/{METABASE_CONFIG_FILE}"
        metabase_destination = f"{staging}/{METABASE_CONFIG_FILE}"
        if ssh.exec_command(f"test -f {shlex.quote(metabase_source)}").success:
            warning = _sanitize_remote_metabase_yaml(ssh, metabase_source, metabase_destination)
            if warning and warnings is not None:
                warnings.append(warning)
        if metabase_vol_path:
            for h2 in ("metabase.db.mv.db", "metabase.db.trace.db"):
                copy_cmds.append(copy_file_cmd(f"{metabase_vol_path}/{h2}", f"{staging}/metabase"))
        copied = _run_checked(
            ssh, keepalive(" && ".join(copy_cmds)), step="copy_files", timeout=300
        )
        pruned = _run_checked(ssh, prune_backup_staging_cmd(staging), step="copy_files")
        for rel in skipped_from_output(copied) + skipped_from_output(pruned):
            _logger.warning("backup_entry_skipped", path=rel)
            if warnings is not None:
                warnings.append(skipped_warning(rel))

        # Get version + file info for manifest
        ver = ssh.exec_command(f'{ROOT_PYTHON} -c "import dango; print(dango.__version__)"')
        dango_version = ver.stdout.strip() if ver.success else "unknown"

        fi = ssh.exec_command(f"find {q_staging} -type f -exec stat --format='%n %s' {{}} \\;")
        files: list[dict[str, Any]] = []
        total_size = 0
        if fi.success:
            for line in fi.stdout.strip().splitlines():
                parts = line.rsplit(" ", 1)
                if len(parts) == 2:
                    try:
                        size = int(parts[1])
                    except ValueError:
                        size = 0
                    files.append(
                        {"path": parts[0].replace(f"{staging}/", "", 1), "size_bytes": size}
                    )
                    total_size += size

        manifest = BackupManifest(
            timestamp=timestamp,
            backup_type=backup_type,
            dango_version=dango_version,
            files=files,
            total_size_bytes=total_size,
            git_commit=git_commit,
            git_branch=git_branch,
            secret_names=server_secret_names(ssh),
            secrets_included=include_secrets,
        )
        manifest_json = json.dumps(asdict(manifest), indent=2)
        _run_checked(
            ssh,
            f"cat > {shlex.quote(staging + '/manifest.json')} << 'MANIFEST_EOF'\n"
            f"{manifest_json}\nMANIFEST_EOF",
            step="write_manifest",
        )
        # New 0600 files only (noclobber): never written through a planted path.
        # Written under a name the backup listing ignores, then renamed: an interrupted
        # tar never leaves a truncated ``*.tar.gz`` that retention or rollback would pick.
        _run_checked(
            ssh,
            keepalive(
                f"(set -C; umask 077; tar -czf - -C {shlex.quote(private)} {archive_name}"
                f" > {shlex.quote(partial_path)})"
            ),
            step="create_archive",
            timeout=600,
        )
        # The manifest goes in before the archive appears: the archive is the commit marker.
        _run_checked(
            ssh,
            f"(set -C; umask 077; cat {shlex.quote(staging + '/manifest.json')}"
            f" > {shlex.quote(manifest_dest)})",
            step="copy_manifest",
        )
        manifest_written = True
        # ``-n``: never over an existing path (a planted link included); old coreutils skip
        # silently, so the partial file still being there means the rename did not happen.
        _run_checked(
            ssh,
            f"mv -T -n {shlex.quote(partial_path)} {shlex.quote(archive_path)}"
            f" && ! [ -e {shlex.quote(partial_path)} ]",
            step="create_archive",
        )
        committed = True
    finally:
        _remove_leftovers(ssh, [p for p in (private, partial_path) if p])
        if manifest_written and not committed:
            # The rename may have happened just before an interruption: only drop a
            # manifest whose archive does not exist.
            with contextlib.suppress(Exception):
                ssh.exec_command(
                    f"[ -e {shlex.quote(archive_path)} ] || rm -f {shlex.quote(manifest_dest)}"
                )

    return archive_path, manifest


def metabase_component_state(body: str) -> str | None:
    """The ``components.metabase`` state in a ``/api/health`` body, or None if it has none.

    None means an older server that still proxies Metabase's own health (or an unreadable
    body): there a 200 response already meant Metabase answered.
    """
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    components = parsed.get("components") if isinstance(parsed, dict) else None
    state = components.get("metabase") if isinstance(components, dict) else None
    return state if isinstance(state, str) else None


def _metabase_reported_ok(body: str) -> bool:
    state = metabase_component_state(body)
    return state is None or state == "ok"


def verify_health(ssh: SSHManager, timeout: int = 90, *, require_metabase: bool = False) -> bool:
    """Poll Dango's ``/api/health`` until it answers 200 or timeout.

    200 means Dango's own web server is up; it does not wait for Metabase. Callers that need
    Metabase usable afterwards (restores, upgrades, anything that gates removing a server) pass
    ``require_metabase=True`` and wait for the ``metabase`` component to report ``ok``.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = ssh.exec_command("curl -sf http://localhost:8800/api/health", timeout=10)
        if result.success and (not require_metabase or _metabase_reported_ok(result.stdout)):
            return True
        time.sleep(5)
    return False


def create_backup(
    ssh: SSHManager,
    *,
    backup_type: str = "pre-deploy",
    restart_services: bool = True,
    on_progress: Callable[[str, str], None] | None = None,
    git_commit: str | None = None,
    git_branch: str | None = None,
    on_server_retention: int = 1,
    include_secrets: bool = False,
) -> BackupResult:
    """Create a backup of all project data on the remote server.

    Stops services, checkpoints databases, creates a tar.gz archive,
    then (optionally) restarts services.

    Args:
        ssh: Connected SSHManager (as root).
        backup_type: Label for the backup manifest (e.g. ``"pre-deploy"``).
        restart_services: If False, services remain stopped after backup.
            Caller is responsible for restarting them.  Useful when the
            caller needs services to stay down (e.g. ``push_deploy``).
        on_progress: Optional ``(step, status)`` callback.
        on_server_retention: Number of on-server backups to keep (default 1).
        include_secrets: If True, include .env and .dlt/secrets.toml in backup.
    """
    start_time = time.monotonic()
    warnings: list[str] = []
    timestamp = time.strftime("%Y%m%d-%H%M%S")

    _sweep_stale_leftovers(ssh)  # first: leftovers of a dead run may be what filled the disk
    _notify(on_progress, "check_disk_space", "running")
    _check_disk_space(ssh)
    _notify(on_progress, "check_disk_space", "done")

    nothing_stopped = False
    start_warning: str | None = None
    # This call starts the services again, so it arms the guard that starts them if the client
    # dies; with restart_services=False the caller owns the restart (and its guard).
    guard = ServiceGuard(ssh, warnings) if restart_services else None
    if guard is not None:
        guard.arm()
        on_progress = guard.watch(on_progress)
    try:
        # Inside the try: an interruption after the stop must still restart the services.
        _notify(on_progress, "stop_services", "running")
        try:
            stop_services(ssh)
        except ComposeStopError:
            nothing_stopped = True  # the services are still (or again) running
            raise
        _notify(on_progress, "stop_services", "done")

        _notify(on_progress, "checkpoint_databases", "running")
        if not _checkpoint_duckdb(ssh):
            warnings.append("DuckDB warehouse not found — skipped checkpoint")
        if not _checkpoint_auth_db(ssh):
            warnings.append("Auth database not found — skipped checkpoint")
        for rel_path in (".dango/dango.db", ".dango/scheduler.db"):
            if warning := _checkpoint_sqlite(ssh, rel_path):
                warnings.append(warning)
        _notify(on_progress, "checkpoint_databases", "done")

        _notify(on_progress, "get_metabase_volume", "running")
        metabase_vol = _get_metabase_volume_path(ssh)
        if metabase_vol is None:
            warnings.append("Metabase Docker volume not found — H2 backup skipped")
        _notify(on_progress, "get_metabase_volume", "done")

        _notify(on_progress, "create_archive", "running")
        archive_path, manifest = _create_archive(
            ssh,
            timestamp,
            metabase_vol,
            backup_type,
            git_commit=git_commit,
            git_branch=git_branch,
            include_secrets=include_secrets,
            warnings=warnings,
        )
        try:
            _notify(on_progress, "create_archive", "done")
        except ServiceGuardFiredError:
            # Made while the site may have started again: it can mix files from before and after,
            # so it must never be picked by a rollback.
            manifest_dest = archive_path.replace(".tar.gz", ".json")
            ssh.exec_command(f"rm -f {shlex.quote(archive_path)} {shlex.quote(manifest_dest)}")
            raise ServiceGuardFiredError("The backup made during the pause was not kept.") from None
    finally:
        if restart_services and not nothing_stopped:
            try:
                _notify(on_progress, "start_services", "running")
            finally:
                start_warning = start_services(ssh)
                if guard is not None:
                    guard.disarm()
            _notify(on_progress, "start_services", "done")
        elif guard is not None:
            guard.disarm()  # nothing was stopped: the services are running
    if start_warning:
        warnings.append(start_warning)

    _notify(on_progress, "rotate_backups", "running")
    rotate_local_backups(ssh, keep=on_server_retention)
    _notify(on_progress, "rotate_backups", "done")

    return BackupResult(
        archive_path=archive_path,
        manifest_path=archive_path.replace(".tar.gz", ".json"),
        manifest=manifest,
        duration_seconds=round(time.monotonic() - start_time, 1),
        warnings=warnings,
    )


def list_local_backups(ssh: SSHManager) -> list[dict[str, Any]]:
    """List backup archives on the remote server, newest first."""
    result = ssh.exec_command(f"ls -1t {BACKUP_DIR}/*.tar.gz 2>/dev/null || true")
    if not result.success or not result.stdout.strip():
        return []

    backups: list[dict[str, Any]] = []
    for line in result.stdout.strip().splitlines():
        path = line.strip()
        if not path:
            continue
        name = path.rsplit("/", 1)[-1]
        size_result = ssh.exec_command(f"stat --format='%s' {shlex.quote(path)} 2>/dev/null")
        try:
            size = int(size_result.stdout.strip()) if size_result.success else 0
        except ValueError:
            size = 0
        date = name[7:22] if name.startswith("backup-") and len(name) >= 22 else ""
        backups.append({"name": name, "path": path, "size_bytes": size, "date": date})
    return backups


def _is_safety_backup(ssh: SSHManager, archive_path: str) -> bool:
    """True if the archive's manifest says it is a pre-restore safety backup."""
    manifest = ssh.exec_command(
        f"cat {shlex.quote(archive_path.replace('.tar.gz', '.json'))} 2>/dev/null"
    )
    if not manifest.success:
        return False
    try:
        return bool(json.loads(manifest.stdout).get("backup_type") == "pre-restore")
    except (ValueError, AttributeError):
        return False


def rollback(
    ssh: SSHManager,
    *,
    backup_path: str | None = None,
    on_progress: Callable[[str, str], None] | None = None,
) -> RestoreResult:
    """Restore from a backup archive on the remote server.

    Uses the most recent backup if *backup_path* is ``None``.
    """
    start_time = time.monotonic()

    _notify(on_progress, "find_backup", "running")
    if backup_path is None:
        # The newest archive after a restore is its own pre-restore safety backup, which
        # holds the state the restore replaced: never the default to roll back to.
        chosen = next(
            (b for b in list_local_backups(ssh) if not _is_safety_backup(ssh, b["path"])), None
        )
        if chosen is None:
            raise CloudProvisioningError("No backups found to restore from")
        backup_path = chosen["path"]
    else:
        if not ssh.exec_command(f"test -f {shlex.quote(backup_path)}").success:
            raise CloudProvisioningError(f"Backup archive not found: {backup_path}")
    _notify(on_progress, "find_backup", "done")

    return restore_from_archive(ssh, backup_path, on_progress=on_progress, _start_time=start_time)


def restore_from_archive(
    ssh: SSHManager,
    archive_path: str,
    *,
    on_progress: Callable[[str, str], None] | None = None,
    require_metabase_volume: bool = True,
    _start_time: float | None = None,
) -> RestoreResult:
    """Low-level restore from an archive path.  Used by rollback() and Spaces restore.

    A backup that holds Metabase's database is refused, before anything changes, when the
    server has no Metabase volume to restore it into; ``require_metabase_volume=False``
    (a migration onto a fresh server) restores the rest and records a warning instead.

    So is a restore while a sync runs on the server. Every source's sync lock is held from
    before the safety backup until the project is written (``restore_source_locks``).
    """
    if _start_time is None:
        _start_time = time.monotonic()
    warnings: list[str] = []

    if not ssh.exec_command(f"test ! -L {shlex.quote(PROJECT_DIR)}").success:
        raise CloudProvisioningError(
            f"{PROJECT_DIR} is a symlink; refusing to restore into it: nothing was restored"
        )

    manifest_path = archive_path.replace(".tar.gz", ".json")
    manifest_result = ssh.exec_command(f"cat {shlex.quote(manifest_path)} 2>/dev/null")
    if manifest_result.success and manifest_result.stdout.strip():
        _notify(on_progress, "read_manifest", "done")

    # Extract and check the archive before anything else, so a refused archive
    # leaves the server untouched (no safety backup, services still running).
    # Generated, unique staging dir: independent of the archive's file name
    # and of the top-level directory name inside the archive.
    staging = make_private_dir(ssh, RESTORE_STAGING_PREFIX, service_access=True)
    _notify(on_progress, "extract_archive", "running")
    extract_checked_archive(
        ssh,
        archive_path,
        staging,
        [METABASE_CONFIG_FILE, *BACKUP_FILES, *BACKUP_DIRS, "metabase"],
    )
    metabase_vol: str | None = None
    try:
        has_h2 = ssh.exec_command(staged_h2_command(staging)).success
        if has_h2:
            metabase_vol = _get_metabase_volume_path(ssh)
            if metabase_vol is None and require_metabase_volume:
                raise CloudProvisioningError(METABASE_VOLUME_MISSING)
        # Before anything stops (stopping dango-web would end a sync it started) or changes.
        locks = hold_over_ssh(ssh, SERVICE_PYTHON, PROJECT_DIR, staging)
    except BaseException:
        _remove_leftovers(ssh, [staging])
        raise
    if locks.warning:
        warnings.append(locks.warning)
    # From the safety backup on, the services are stopped: if this client dies, the guard
    # starts them again on the server.
    guard = ServiceGuard(ssh, warnings)
    # An earlier restore that did not finish left its marker: the backup to go back to is the one
    # it recorded, from before it; this run's safety backup holds its half-restored state.
    earlier = earlier_marker(ssh, PROJECT_DIR)
    safety_path: str | None = rollback_target(earlier, None)  # named when this restore stops
    this_safety: str | None = None
    try:
        _notify(on_progress, "extract_archive", "done")
        guard.arm()
        on_progress = guard.watch(on_progress)

        # Pre-restore safety backup — covers all three restore paths
        # (rollback(), _backup_restore_from_local(), and migrate.py all flow
        # through restore_from_archive).  on_server_retention=999 is an
        # intentionally large value to prevent rotation from deleting this
        # safety backup before the restore completes.
        _notify(on_progress, "pre_restore_backup", "running")
        try:
            safety = create_backup(
                ssh,
                backup_type="pre-restore",
                restart_services=False,
                on_server_retention=999,
                on_progress=guard.watch(None),  # its steps are checkpoints too
            )
            warnings.append(f"Pre-restore safety backup created: {safety.archive_path}")
            this_safety = safety.archive_path
            safety_path = rollback_target(earlier, this_safety)
            safety_ok = True
        except ServiceGuardFiredError:
            raise
        except Exception as exc:
            safety_ok = False
            warnings.append(f"Pre-restore safety backup skipped (continuing): {exc}")
            _logger.warning("pre_restore_backup_failed", error=str(exc))
        _notify(on_progress, "pre_restore_backup", "done")

        _notify(on_progress, "stop_services", "running")
        stop_services(ssh)
        _notify(on_progress, "stop_services", "done")
    except ComposeStopError:
        # stop_services left the services running (or put them back): a second start would wait on
        # the helper lock again for nothing.
        locks.release()
        guard.disarm()
        _remove_leftovers(ssh, [staging])
        raise
    except BaseException as exc:
        # The safety backup stopped the services and the extracted archive holds project
        # data: put the services back and drop the copy before the interruption propagates.
        locks.release()
        with contextlib.suppress(Exception):
            start_services(ssh)
            guard.disarm()  # only once the services were started here
        _remove_leftovers(ssh, [staging])
        if isinstance(exc, ServiceGuardFiredError):
            raise _restore_stopped(
                exc, safety_path, partly_applied=False, latest=this_safety
            ) from None
        raise

    # Every copy command holds a shared lock on staging while it runs, so a copy the client stopped
    # waiting for is seen: the cleanup leaves staging in place, the client waits for it before it
    # starts the services, and so do the sync-lock holder and the restart guard.
    copy_lock = f"exec 9<{shlex.quote(staging)} && flock -s 9 && "
    services_restarted = False
    leave_stopped = False  # a copy may still be running: the restart guard starts the site later
    copies_started = False
    files_copied = False  # the project files were copied: a stop now leaves a partial restore
    has_warehouse = False  # the archive brings back the warehouse (the dlt state is moved aside)
    private_dir = ""
    kept_dir = ""
    moved_aside: list[str] = []
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        try:
            _notify(on_progress, "restore_files", "running")
            # Sanitize Metabase metadata as root into a fresh private directory
            # (never into staging or the project tree), then let the service user read it.
            metabase_source = f"{staging}/{METABASE_CONFIG_FILE}"
            if ssh.exec_command(f"test -f {shlex.quote(metabase_source)}").success:
                try:
                    private_dir = make_private_dir(ssh, "dango-restore-meta", service_access=True)
                except CloudProvisioningError:
                    private_dir = ""
                if not private_dir:
                    warnings.append("Metabase metadata omitted: no private temporary directory")
                else:
                    sanitized = f"{private_dir}/{SANITIZED_METABASE_NAME}"
                    warning = _sanitize_remote_metabase_yaml(ssh, metabase_source, sanitized)
                    if warning:
                        warnings.append(warning)
                    q_file = shlex.quote(sanitized)
                    _run_checked(
                        ssh,
                        f"if [ -f {q_file} ]; then chown {SERVICE_USER}:{SERVICE_USER} {q_file}; fi",
                        step="restore_files",
                    )
            # The old notebooks/ is renamed into a directory no runner can reach, not deleted.
            kept_dir = make_private_dir(ssh, "dango-restore-kept", service_write=True)
            # Before the first project file changes: syncs are refused until the last step is
            # done, so a client that dies part-way never leaves a half-restored site syncing.
            try:
                _run_checked(
                    ssh,
                    restore_marker_cmd(PROJECT_DIR, archive_path, safety_path, latest=this_safety),
                    step="restore_files",
                )
            except CloudProvisioningError as marker_exc:
                raise CloudProvisioningError(marker_write_failed(marker_exc)) from marker_exc
            # Project files are written as the service user, which owns the project tree.
            copies_started = True
            _run_checked(ssh, hand_staging_to_service_user_cmd(staging), step="restore_files")
            q_staged_warehouse = shlex.quote(f"{staging}/{WAREHOUSE_FILE}")
            has_warehouse = ssh.exec_command(f"test -f {q_staged_warehouse}").success
            restore_cmds: list[str] = []
            for db_path in DATABASE_FILES:
                # Each database is copied next to itself and renamed into place, so a full disk
                # never leaves it half-written.  Its leftover WAL is cleared just before the
                # rename, or it is replayed into the restored file on the next open; without a
                # safety backup the WAL may hold the only copy of recent writes, so it is moved
                # aside instead.  The staged copy is then removed, so the copy of its directory
                # (data/) does not write it again in place.  The warehouse's dlt state is moved
                # aside last, right before its rename, and put back if the rename fails.
                clear: list[str] = []
                undo: list[str] = []
                for side in (f"{PROJECT_DIR}/{s}" for s in wal_sidecar_names(db_path)):
                    q = shlex.quote(side)
                    if safety_ok:
                        clear.append(f"{AS_SERVICE_USER} rm -f {q}")
                    else:
                        kept = shlex.quote(f"{side}.pre-restore-{stamp}")
                        clear.append(f"if [ -e {q} ]; then {AS_SERVICE_USER} mv -f {q} {kept}; fi")
                        moved_aside.append(f"{side}.pre-restore-{stamp}")
                if db_path == WAREHOUSE_FILE:
                    clear.append(set_aside_pipeline_state_cmd(PROJECT_DIR, stamp))
                    undo.append(put_back_pipeline_state_cmd(PROJECT_DIR))
                restore_cmds.append(
                    restore_file_cmd(
                        f"{staging}/{db_path}",
                        f"{PROJECT_DIR}/{db_path}",
                        ["k="],  # the put-back never reads a $k from elsewhere
                        before_rename=clear,
                        undo=undo,
                        remove_source=True,
                    )
                )
            auth_warning = _auth_config_refusal(ssh, staging)
            skip_auth_config = auth_warning is not None
            if auth_warning:
                warnings.append(auth_warning)
            for fpath in BACKUP_FILES:
                if fpath in DATABASE_FILES or (fpath == AUTH_CONFIG_FILE and skip_auth_config):
                    continue
                restore_cmds.append(
                    restore_file_cmd(f"{staging}/{fpath}", f"{PROJECT_DIR}/{fpath}")
                )
            if private_dir:
                restore_cmds.append(
                    restore_file_cmd(
                        f"{private_dir}/{SANITIZED_METABASE_NAME}",
                        f"{PROJECT_DIR}/{METABASE_CONFIG_FILE}",
                    )
                )
            for dpath in BACKUP_DIRS:
                restore_cmds.append(restore_backup_dir_cmd(staging, PROJECT_DIR, dpath, kept_dir))
            guard.checkpoint()
            # The last check runs in the copy's own command: a sleep just before it changes nothing.
            # The guard's check comes first: the lock prefix ends in `&&`, so a failed flock stops it.
            copy_cmd = keepalive(copy_lock + " && ".join(restore_cmds))
            _run_guarded(ssh, guard, copy_cmd, step="restore_files", timeout=300)
            files_copied = True
            if has_warehouse:
                warnings.append(DUPLICATE_ROWS_WARNING)
            for kept_path in moved_aside:
                if ssh.exec_command(f"test -e {shlex.quote(kept_path)}").success:
                    warnings.append(f"Live database WAL kept (no safety backup): {kept_path}")
            _notify(on_progress, "restore_files", "done")

            _notify(on_progress, "restore_metabase", "running")
            if metabase_vol:
                h2_cmds = [
                    restore_volume_file_cmd(f"{staging}/metabase/{h2}", metabase_vol, h2)
                    for h2 in ("metabase.db.mv.db", "metabase.db.trace.db")
                ]
                h2_cmds.append(clear_metabase_lock_state_cmd(PROJECT_DIR))
                h2_cmd = keepalive(copy_lock + " && ".join(h2_cmds))
                _run_guarded(ssh, guard, h2_cmd, step="restore_metabase", timeout=300)
            elif has_h2:
                warnings.append("Metabase Docker volume not found — H2 restore skipped")
            _notify(on_progress, "restore_metabase", "done")

            _notify(on_progress, "fix_ownership", "running")
            _run_checked(ssh, "chown -R dango:dango /srv/dango/project", step="fix_ownership")
            # the restore can recreate protected paths without their denials (services are stopped)
            from dango.platform.cloud import runner_reapply

            runner_reapply.reapply(ssh, warnings)
            _notify(on_progress, "fix_ownership", "done")
            if not ssh.exec_command(clear_restore_marker_cmd(PROJECT_DIR)).success:
                warnings.append(marker_left_warning(PROJECT_DIR))
        except BaseException as exc:
            # Only a step that answered (an exit status) is over on the server; after a timeout,
            # a lost connection or Ctrl-C its command may still be running there.
            answered = isinstance(exc, CloudProvisioningError)
            waited = copies_started and not answered
            if waited:
                # Nothing may start, or change permissions, beside files still being replaced.
                leave_stopped = not _wait_for_copy(ssh, guard, staging)
            if copies_started and not leave_stopped:
                # A failed copy leaves a partial, root-owned restore; give it back
                # to the service user before services restart on it.
                with contextlib.suppress(Exception):  # best effort; keep the original error
                    ssh.exec_command("chown -R dango:dango /srv/dango/project")
                # notebooks/ may already be recreated without its ACL; put it back before services start
                from dango.platform.cloud import runner_reapply

                # the error that follows discards `warnings`, so a failed re-apply is logged here
                seen = len(warnings)
                try:
                    runner_reapply.reapply(ssh, warnings)
                except Exception as reapply_exc:  # keep the original error
                    warnings.append(f"Runner permissions not re-applied: {reapply_exc}")
                for note in warnings[seen:]:
                    _logger.warning("runner_permissions_not_reapplied", detail=note)
            if isinstance(exc, ServiceGuardFiredError):
                raise _restore_stopped(
                    exc,
                    safety_path,
                    partly_applied=files_copied,
                    syncs_refused=copies_started,
                    latest=this_safety,
                ) from None
            if copies_started:
                # Files may have changed: say how to get back, and what the moved dlt state means.
                # A step that did not answer may have got further than the client saw: warn
                # whenever a warehouse is restored.
                failure = RestoreFailedError(
                    exc,
                    safety_path,
                    duplicates=has_warehouse
                    and (not answered or _state_moved(ssh, staging, stamp)),
                    partly_applied=files_copied,
                    still_running=leave_stopped,
                    waited=waited and not leave_stopped,
                    guard_armed=guard.armed,
                    syncs_refused=True,  # its marker was written before the first copy
                    latest=this_safety,
                )
                if isinstance(exc, Exception):
                    raise failure from exc
                print(f"\n{failure}", file=sys.stderr)  # Ctrl-C goes on; the way back is shown
            raise
        finally:
            # A copy the client stopped waiting for may still use staging (and kept_dir, to put
            # the old notebooks back): its shared lock on staging keeps all three in place.
            _remove_leftovers(
                ssh,
                [p for p in (staging, private_dir, kept_dir) if p],
                busy=staging,
            )
    finally:
        try:
            locks.release()  # the project is written: syncs may run once services start
            if not leave_stopped:
                _notify(on_progress, "start_services", "running")
        finally:
            if not leave_stopped:
                _start_after_restore(ssh, guard, warnings)
                services_restarted = True
        if not leave_stopped:
            _notify(on_progress, "start_services", "done")

    _notify(on_progress, "verify_health", "running")
    health_ok = verify_health(ssh, require_metabase=True)
    if not health_ok:
        warnings.append("Health check did not pass within 90 seconds")
    _notify(on_progress, "verify_health", "done")

    return RestoreResult(
        restored_from=archive_path,
        services_restarted=services_restarted,
        health_check_passed=health_ok,
        duration_seconds=round(time.monotonic() - _start_time, 1),
        warnings=warnings,
    )


def _start_after_restore(ssh: SSHManager, guard: ServiceGuard, warnings: list[str]) -> None:
    """Start the services a restore stopped, then disarm its restart guard."""
    try:
        # A server set up fresh (migrate) has the helper but no pinned project yet.
        from dango.platform.cloud.compose_migrate import ensure_pinned

        ensure_pinned(ssh, warnings)
    except Exception as exc:
        warnings.append(f"The compose helper could not be prepared: {exc}")
    start_services(ssh)
    guard.disarm()


def _wait_for_copy(ssh: SSHManager, guard: ServiceGuard, staging: str) -> bool:
    """Wait until no copy command holds its shared lock on *staging*; False if cut short.

    For a copy the client stopped waiting for (timeout, lost connection, Ctrl-C).  Each attempt
    waits up to :data:`COPY_WAIT_SECONDS`; the restart guard is re-armed between them, so it does
    not fire during a long wait.  Ctrl-C, a lost connection or an unexpected answer end the wait:
    the caller then starts nothing.
    """
    q = shlex.quote(staging)
    command = (
        f"[ ! -d {q} ] || {{ exec 9<{q} && "
        f"flock -x -w {COPY_WAIT_SECONDS} -E {_STILL_COPYING} 9; }}"
    )
    print(
        "\nThe server may still be copying the restore's files: waiting for that copy to end "
        "before the site is started again (Ctrl-C leaves the site stopped).",
        file=sys.stderr,
    )
    try:
        while True:
            guard.rearm()
            result = ssh.exec_command(command, timeout=COPY_WAIT_SECONDS + 60)
            if result.success:
                return True
            if result.exit_code != _STILL_COPYING:
                _logger.warning("restore_copy_wait_failed", exit_code=result.exit_code)
                return False
    except KeyboardInterrupt:
        return False
    except Exception as exc:
        _logger.warning("restore_copy_wait_failed", error_type=type(exc).__name__)
        return False


def make_private_dir(
    ssh: SSHManager, prefix: str, *, service_access: bool = False, service_write: bool = False
) -> str:
    """Create a fresh, uniquely named directory under :data:`RESTORE_STAGING_ROOT`; return its path.

    Root-only (``0700``), or ``root:dango 0750`` with *service_access* so the service user can
    read what root hands it there (``0770`` with *service_write*).  Removed again if it could not be fully set up.
    """
    path = f"{RESTORE_STAGING_ROOT}/{prefix}-{uuid.uuid4().hex}"
    result = ssh.exec_command(
        private_dir_cmd(path, service_access=service_access, service_write=service_write)
    )
    if not result.success:
        _remove_leftovers(ssh, [path])
        raise CloudProvisioningError(
            f"Could not create a private directory for the restore: "
            f"{result.stderr.strip() or f'exit {result.exit_code}'}"
        )
    return path


def _remove_leftovers(ssh: SSHManager, paths: list[str], *, busy: str | None = None) -> None:
    """Best-effort ``rm -rf`` of temporary directories; a failure is logged, never raised.

    A path with something mounted at or below it, or that cannot be checked, is left in place.
    So is everything while a command still holds its shared ``flock`` on directory *busy* (a
    restore copy the client stopped waiting for); the stale-leftover sweep removes it later.
    The directories may hold copies of project data (and secrets), so a leftover is named.
    """
    removable: list[str] = []
    reasons: list[str] = []
    for path in paths:
        try:
            checked = ssh.exec_command(leftover_check_cmd(shlex.quote(path)))
            if checked.success:
                removable.append(path)
            else:
                reasons.append(checked.stderr.strip())
        except Exception as exc:  # cleanup must never mask the operation's own outcome
            reasons.append(f"{path}: not checked for mounts ({type(exc).__name__})")
    failed = False
    if removable:
        try:
            command = "rm -rf " + " ".join(shlex.quote(p) for p in removable)
            if busy:
                q_busy = shlex.quote(busy)
                command = f"{{ [ ! -d {q_busy} ] || {{ exec 9<{q_busy} && flock -x -n 9; }}; }} && {command}"
            failed = not ssh.exec_command(command).success
        except Exception:  # as above
            failed = True
    not_removed = [p for p in paths if failed or p not in removable]
    if not_removed:
        _logger.warning("temporary_directory_not_removed", paths=not_removed, reasons=reasons)


def _auth_config_refusal(ssh: SSHManager, staging: str) -> str | None:
    """Warning if the staged ``auth.yml`` must not be restored, else ``None``.

    Refused when it is larger than :data:`AUTH_CONFIG_MAX_BYTES` (too large to check in
    full) or does not say ``enabled: true``; an absent file needs no warning.
    """
    # Read as the service user: it owns the staged tree, so root never reads a path it could
    # have turned into a link.
    staged = shlex.quote(f"{staging}/{AUTH_CONFIG_FILE}")
    if not ssh.exec_command(f"{AS_SERVICE_USER} test -f {staged}").success:
        return None
    size = ssh.exec_command(f"{AS_SERVICE_USER} cat {staged} | wc -c")
    if not size.success or not size.stdout.strip().isdigit():
        return AUTH_CONFIG_SKIPPED_WARNING
    if int(size.stdout.strip()) > AUTH_CONFIG_MAX_BYTES:
        return AUTH_CONFIG_OVERSIZED_WARNING
    result = ssh.exec_command(f"{AS_SERVICE_USER} cat {staged}")
    if result.success and auth_config_keeps_auth_on(result.stdout):
        return None
    return AUTH_CONFIG_SKIPPED_WARNING


#: Minutes after which a ``*.partial`` archive or orphaned manifest is a dead run's leftover
#: (longer than the slowest ``tar``, 600 s).
_STALE_FILE_MINUTES = 15
#: Staging directories: a directory's mtime only changes when children are added or removed,
#: so a live tar or restore can look old, and restore/rollback/resize/migrate take no deploy
#: lock. Far above any operation, including the scheduled backup's TimeoutStartSec=900.
_STALE_STAGING_MINUTES = 360


def _sweep_stale_leftovers(ssh: SSHManager) -> None:
    """Remove what a backup or restore whose client died could not clean up.

    ``find`` never follows links; only root-owned entries directly in ``/tmp``, the private restore directory and the
    backup directory are touched.  A directory with something mounted at or below it, or that cannot be checked
    for that, is left in place.
    """
    names = " -o ".join(
        f"-name {shlex.quote(n)}"
        for n in (
            "dango-backup.*",
            "dango-restore-staging-*",
            "dango-restore-upload-*",
            "dango-restore-meta-*",
            "dango-restore-kept-*",
        )
    )
    backup_dir = shlex.quote(BACKUP_DIR)
    orphan_manifests = (
        'for f; do [ -e "${f%.json}.tar.gz" ] || rm -f "$f"; done'  # no sibling archive
    )
    for command in (
        f"find {backup_dir} -maxdepth 1 -type f"
        f" -name {shlex.quote('backup-*.tar.gz.partial')} -mmin +{_STALE_FILE_MINUTES} -delete",
        f"find {backup_dir} -maxdepth 1 -type f -name {shlex.quote('backup-*.json')}"
        f" -mmin +{_STALE_FILE_MINUTES} -exec sh -c {shlex.quote(orphan_manifests)} sh {{}} +",
        f"find /tmp {shlex.quote(RESTORE_STAGING_ROOT)} -maxdepth 1 -type d -user root"
        f" \\( {names} \\)"
        f" -mmin +{_STALE_STAGING_MINUTES}"
        f" -exec {leftover_check_cmd('{}')} \\; -exec rm -rf {{}} +",
    ):
        try:
            for line in ssh.exec_command(command).stderr.splitlines():
                if line.startswith(KEPT_MARKER):
                    _logger.warning("leftover_directory_kept", detail=line[len(KEPT_MARKER) :])
        except Exception:
            _logger.warning("stale_leftover_sweep_failed", exc_info=True)


def rotate_local_backups(ssh: SSHManager, keep: int = MAX_LOCAL_BACKUPS) -> int:
    """Delete old backup archives beyond the retention limit."""
    result = ssh.exec_command(f"ls -1t {BACKUP_DIR}/*.tar.gz 2>/dev/null || true")
    if not result.success or not result.stdout.strip():
        return 0
    archives = [line.strip() for line in result.stdout.strip().splitlines() if line.strip()]
    if len(archives) <= keep:
        return 0
    to_delete = archives[keep:]
    if to_delete and len(to_delete) == len(archives):
        _logger.warning("skip_rotate_last_backup", keep=keep, archive_count=len(archives))
        return 0
    deleted = 0
    for archive in to_delete:
        ssh.exec_command(
            f"rm -f {shlex.quote(archive)} {shlex.quote(archive.replace('.tar.gz', '.json'))}"
        )  # cleanup: silent OK
        deleted += 1
    return deleted
