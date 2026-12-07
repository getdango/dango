"""dango/platform/cloud/server_status.py

Server status collection for Dango cloud deployments.

Gathers system resource metrics (CPU, RAM, disk), service status, and
application data (DuckDB size, sync history, versions) via SSH commands.
All collection is fault-tolerant — missing data returns ``None`` fields,
never raises.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from typing import Any

from dango.platform.cloud.isolation_status import format_isolation_line, get_isolation

# SSHManager is lazy-imported to keep module importable without paramiko.


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ServiceInfo:
    """Status of a single service on the remote server."""

    name: str
    status: str  # "running", "stopped", "not-found", etc.


@dataclass(frozen=True)
class ServerStatus:
    """Snapshot of remote server health and application state.

    All optional fields default to ``None`` for graceful missing-data handling.
    """

    # Resources
    cpu_usage_pct: float | None = None
    ram_total_mb: int | None = None
    ram_used_mb: int | None = None
    disk_total_mb: int | None = None
    disk_used_mb: int | None = None
    disk_available_mb: int | None = None

    # Services
    services: list[ServiceInfo] = field(default_factory=list)

    # Application data
    duckdb_size_bytes: int | None = None
    dango_version: str | None = None
    last_deploy: str | None = None
    last_backup: str | None = None
    last_sync_per_source: dict[str, str] = field(default_factory=dict)

    # Deployment version info (from deployments.jsonl)
    deployed_git_commit: str | None = None
    deployed_git_branch: str | None = None
    deployed_at: str | None = None
    deployed_by: str | None = None

    # Docker access: "helper", "group (fallback)", "migrating", "none" or "unknown"
    docker_access: str = "unknown"
    # Version recorded by the server (root-owned server-version.json); None when unknown
    server_recorded_version: str | None = None
    # Script and notebook isolation: "on (loopback restricted)", "disabled (admin opt-out)",
    # "NOT enabled: run dango remote upgrade", "not enforced: ..." (installed Dango predates
    # it) or "unknown"
    isolation: str = "unknown"


# ---------------------------------------------------------------------------
# SSH-based collection
# ---------------------------------------------------------------------------

_DUCKDB_PATH = "/srv/dango/project/data/warehouse.duckdb"
_VENV_PYTHON = "/srv/dango/venv/bin/python3"
_SYNC_HISTORY = "/srv/dango/project/.dango/state/sync_history.jsonl"
_DEPLOY_TIMESTAMP = "/srv/dango/project/.dango/state/deploy_timestamp"
_DEPLOY_JOURNAL = "/srv/dango/project/.dango/state/deployments.jsonl"
_BACKUP_DIR = "/srv/dango/backups/deploy"
_SYNC_HISTORY_TAIL = 50  # Recent lines to read — sufficient for per-source latest timestamps


def collect_server_status(ssh: Any, cloud_config: Any) -> ServerStatus:
    """Collect server status via SSH.

    All commands use ``2>/dev/null`` and check ``result.success`` — missing
    data returns ``None``, never errors.

    Args:
        ssh: Connected ``SSHManager`` instance.
        cloud_config: ``CloudConfig`` with deployment metadata.

    Returns:
        ``ServerStatus`` snapshot with available metrics.
    """
    deploy_info = _get_deployment_info(ssh)
    docker_access, recorded_version = _get_docker_access(ssh)
    isolation = format_isolation_line(get_isolation(ssh))
    return ServerStatus(
        cpu_usage_pct=_get_cpu_usage(ssh),
        ram_total_mb=_get_ram(ssh, "total"),
        ram_used_mb=_get_ram(ssh, "used"),
        disk_total_mb=_get_disk(ssh, "total"),
        disk_used_mb=_get_disk(ssh, "used"),
        disk_available_mb=_get_disk(ssh, "available"),
        services=_get_services(ssh),
        duckdb_size_bytes=_get_duckdb_size(ssh),
        dango_version=_get_dango_version(ssh),
        last_deploy=_get_last_deploy(ssh),
        last_backup=_get_last_backup(ssh),
        last_sync_per_source=_get_sync_history(ssh),
        deployed_git_commit=deploy_info.get("git_commit"),
        deployed_git_branch=deploy_info.get("git_branch"),
        deployed_at=deploy_info.get("deployed_at"),
        deployed_by=deploy_info.get("deployed_by"),
        docker_access=docker_access,
        server_recorded_version=recorded_version,
        isolation=isolation,
    )


_VERSION_RE = re.compile(r"[0-9][0-9A-Za-z.+!_-]{0,31}")
_RECORD_MAX_BYTES = 4096

# One call, run as root: marker (same test as ``uses_helper()``: regular file, uid 0, not
# group/other-writable), the dango account's groups, then the version record. On servers
# not yet migrated ``dango`` owns /srv/dango, so the record is only read when /srv/dango and
# the file are root-owned, not group/other-writable and the file is a regular file (never a
# FIFO or symlink), and the read is time-limited. The client parses it as data.
_DOCKER_ACCESS_CMD = (
    "ROOT=0; S=/srv/dango; M=$S/compose/active; V=$S/server-version.json; "
    'safe() { [ -n "$(find "$2" -maxdepth 0 -type "$1" -uid "$ROOT" ! -perm /022 '
    '2>/dev/null)" ]; }; '
    'if safe f "$M"; then echo marker=1; else echo marker=0; fi; '
    'g=$(id -nG dango 2>/dev/null) && echo "groups=$g"; echo ---; '
    f'if safe d "$S" && safe f "$V"; then timeout 5 head -c {_RECORD_MAX_BYTES} "$V" '
    "2>/dev/null; fi; true"
)


def _parse_docker_access(stdout: str) -> tuple[str, str | None]:
    """Parse the probe output; anything missing or garbled yields ``unknown``."""
    head, _, record = stdout.partition("\n---\n")
    marker: str | None = None
    groups: list[str] | None = None
    for line in head.splitlines():
        if line.startswith("marker="):
            marker = line[len("marker=") :].strip()
        elif line.startswith("groups="):
            groups = line[len("groups=") :].split()
    version: str | None = None
    recorded_group = False
    recorded_migrating = False
    try:
        data = json.loads(record)
        raw = data.get("dango") if isinstance(data, dict) else None
        if isinstance(raw, str) and _VERSION_RE.fullmatch(raw):
            from packaging.version import Version

            Version(raw)
            version = raw
            recorded_group = data.get("docker_access") == "group"
            recorded_migrating = data.get("docker_access") == "migrating"
    except (ValueError, RecursionError):  # includes JSONDecodeError and InvalidVersion
        version = None
    if marker not in ("0", "1") or not groups:
        return "unknown", version
    in_group = "docker" in groups
    if marker == "1":
        return ("migrating" if in_group or recorded_migrating else "helper"), version
    if in_group:
        return ("group (fallback)" if recorded_group else "group (legacy)"), version
    return "none", version


def _get_docker_access(ssh: Any) -> tuple[str, str | None]:
    """Docker access mode and recorded server version, ``unknown`` when unreadable."""
    from dango.exceptions import CloudSSHError

    try:
        result = ssh.exec_command(_DOCKER_ACCESS_CMD)
    except CloudSSHError:
        return "unknown", None
    if not result.success or not isinstance(result.stdout, str):
        return "unknown", None
    return _parse_docker_access(result.stdout)


def docker_access_state(ssh: Any) -> str:
    """How the server reaches Docker (``helper``, ``group (fallback)``, ...), ``unknown`` if unreadable."""
    return _get_docker_access(ssh)[0]


def local_client_version() -> str:
    """Version of the Dango client running this command."""
    from dango import __version__

    return str(__version__)


def client_version_warning(server_version: str | None, local_version: str) -> str | None:
    """Warning text when the local client is older than the recorded server version."""
    if not server_version:
        return None
    from packaging.version import InvalidVersion, Version

    try:
        if Version(local_version) >= Version(server_version):
            return None
    except InvalidVersion:
        return None
    return (
        f"This server was upgraded by Dango {server_version}; you are running "
        f"{local_version}. Upgrade your local Dango (pip install -U getdango) "
        "before managing this server."
    )


def _get_deployment_info(ssh: Any) -> dict[str, str | None]:
    """Read last entry from remote deployments.jsonl for version info."""
    from dango.platform.cloud.deploy_journal import get_latest_deployment

    entry = get_latest_deployment(ssh)
    if not entry:
        return {}
    return {
        "git_commit": entry.get("git_commit"),
        "git_branch": entry.get("git_branch"),
        "deployed_at": entry.get("timestamp"),
        "deployed_by": entry.get("deployer"),
    }


def _get_cpu_usage(ssh: Any) -> float | None:
    """Parse CPU usage from ``top -bn1``."""
    result = ssh.exec_command("top -bn1 -p0 2>/dev/null | grep '%Cpu'")
    if not result.success or not result.stdout.strip():
        return None
    try:
        # Format: %Cpu(s):  1.5 us,  0.3 sy, ... 97.2 id, ...
        for part in result.stdout.split(","):
            if part.strip().endswith("id"):
                idle = float(part.strip().split()[0])
                return round(100.0 - idle, 1)
    except (ValueError, IndexError):  # noqa: BLE001
        pass
    return None


def _get_ram(ssh: Any, field_name: str) -> int | None:
    """Parse RAM from ``free -m``.

    Args:
        field_name: "total" or "used".
    """
    result = ssh.exec_command("free -m 2>/dev/null")
    if not result.success or not result.stdout.strip():
        return None
    try:
        for line in result.stdout.splitlines():
            if line.startswith("Mem:"):
                parts = line.split()
                if field_name == "total":
                    return int(parts[1])
                if field_name == "used":
                    return int(parts[2])
    except (ValueError, IndexError):  # noqa: BLE001
        pass
    return None


def _get_disk(ssh: Any, field_name: str) -> int | None:
    """Parse disk usage from ``df -BM``.

    Args:
        field_name: "total", "used", or "available".
    """
    result = ssh.exec_command("df -BM /srv/dango 2>/dev/null")
    if not result.success or not result.stdout.strip():
        return None
    try:
        lines = result.stdout.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            # Columns: Filesystem 1M-blocks Used Available Use% Mounted
            idx = {"total": 1, "used": 2, "available": 3}.get(field_name)
            if idx is not None:
                return int(parts[idx].rstrip("M"))
    except (ValueError, IndexError):  # noqa: BLE001
        pass
    return None


def _get_services(ssh: Any) -> list[ServiceInfo]:
    """Check status of dango-web, caddy, and metabase container."""
    services: list[ServiceInfo] = []

    for unit in ("dango-web", "caddy"):
        result = ssh.exec_command(f"systemctl is-active {unit} 2>/dev/null")
        # is-active prints the state and exits non-zero for every state but "active";
        # exit 4 means there is no such unit (it still prints "inactive").
        missing = result.exit_code == 4 or not result.stdout.strip()
        status = "not-found" if missing else result.stdout.strip()
        services.append(ServiceInfo(name=unit, status=status))

    # Metabase runs as a Docker container — use docker ps with name filter
    # to match Compose v2 naming (e.g. dango-project-metabase-1)
    result = ssh.exec_command(
        "docker ps -a --filter 'name=metabase' --format '{{.Status}}' 2>/dev/null"
    )
    raw = result.stdout.strip() if result.success else ""
    if raw:
        status = "running" if raw.lower().startswith("up") else "stopped"
    else:
        status = "not-found"
    services.append(ServiceInfo(name="metabase", status=status))

    return services


def _get_duckdb_size(ssh: Any) -> int | None:
    """Get DuckDB file size in bytes."""
    result = ssh.exec_command(f"runuser -u dango -- stat --format=%s {_DUCKDB_PATH} 2>/dev/null")
    if not result.success or not result.stdout.strip():
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def _get_dango_version(ssh: Any) -> str | None:
    """Get installed dango version from remote venv."""
    result = ssh.exec_command(
        f'cd / && {_VENV_PYTHON} -I -c "import dango; print(dango.__version__)" 2>/dev/null'
    )
    if not result.success or not result.stdout.strip():
        return None
    return str(result.stdout.strip())


def _get_last_deploy(ssh: Any) -> str | None:
    """Read last deploy timestamp."""
    # As dango: root must not read through a link the service user planted at this path.
    result = ssh.exec_command(f"runuser -u dango -- cat {_DEPLOY_TIMESTAMP} 2>/dev/null")
    if not result.success or not result.stdout.strip():
        return None
    return str(result.stdout.strip())


def _get_last_backup(ssh: Any) -> str | None:
    """Get most recent backup filename (contains timestamp)."""
    result = ssh.exec_command(f"runuser -u dango -- ls -t {_BACKUP_DIR} 2>/dev/null | head -1")
    if not result.success or not result.stdout.strip():
        return None
    return str(result.stdout.strip())


def _get_sync_history(ssh: Any) -> dict[str, str]:
    """Parse per-source last sync timestamps from sync_history.jsonl."""
    result = ssh.exec_command(
        f"runuser -u dango -- tail -{_SYNC_HISTORY_TAIL} {_SYNC_HISTORY} 2>/dev/null"
    )
    if not result.success or not result.stdout.strip():
        return {}
    latest: dict[str, str] = {}
    for line in result.stdout.strip().splitlines():
        try:
            entry: dict[str, Any] = json.loads(line)
            source = entry.get("source", "")
            timestamp = entry.get("timestamp", entry.get("completed_at", ""))
            if source and timestamp:
                latest[source] = timestamp
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue
    return latest


# ---------------------------------------------------------------------------
# PyPI version check (runs locally, not via SSH)
# ---------------------------------------------------------------------------


def check_latest_pypi_version(
    *, include_pre: bool = False, certificate_hint: bool = False
) -> str | None:
    """Check the latest ``getdango`` version on PyPI.

    Args:
        include_pre: If ``True``, include pre-release versions (alpha, beta, rc).
            When ``False`` (default), returns the latest stable version only.
        certificate_hint: Print guidance when the failure is a certificate error.

    Returns the version string (e.g. ``"1.0.0"``) or ``None`` on any failure
    (network error, timeout, unexpected response format).
    """
    try:
        import httpx  # noqa: E402
    except ImportError:
        return None

    try:
        response = httpx.get(
            "https://pypi.org/pypi/getdango/json",
            timeout=5.0,
            follow_redirects=True,
        )
        if response.status_code == 200:
            data: dict[str, Any] = response.json()
            if include_pre:
                from packaging.version import Version

                releases = data.get("releases", {})
                versions = [v for v in releases if releases[v]]
                if versions:
                    return str(max(versions, key=Version))
                # Fall through to stable version if no releases found
            version: str | None = data.get("info", {}).get("version")
            return version
    except Exception as exc:  # noqa: BLE001 — intentionally broad for resilience
        if certificate_hint:
            from dango.utils.tls_errors import is_certificate_error, print_certificate_guidance

            if is_certificate_error(exc):
                print_certificate_guidance()
    return None


# ---------------------------------------------------------------------------
# Local resource usage (for the web endpoint running ON the cloud server)
# ---------------------------------------------------------------------------


def get_local_resource_usage() -> dict[str, Any]:
    """Collect local resource metrics without psutil.

    Uses ``shutil.disk_usage()`` for disk and ``/proc/`` for RAM/CPU on Linux.
    Returns ``None`` values for metrics that cannot be collected (e.g. on macOS).
    """
    result: dict[str, Any] = {
        "cpu_usage_pct": None,
        "ram_total_mb": None,
        "ram_used_mb": None,
        "disk_total_mb": None,
        "disk_used_mb": None,
        "disk_free_mb": None,
    }

    # Disk — works on all platforms
    try:
        usage = shutil.disk_usage("/srv/dango")
        result["disk_total_mb"] = usage.total // (1024 * 1024)
        result["disk_used_mb"] = usage.used // (1024 * 1024)
        result["disk_free_mb"] = usage.free // (1024 * 1024)
    except OSError:  # noqa: BLE001
        pass

    # RAM — Linux only (/proc/meminfo)
    try:
        with open("/proc/meminfo") as f:
            meminfo: dict[str, int] = {}
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    meminfo[key] = int(parts[1])  # kB
            total_kb = meminfo.get("MemTotal", 0)
            available_kb = meminfo.get("MemAvailable", 0)
            if total_kb:
                result["ram_total_mb"] = total_kb // 1024
                result["ram_used_mb"] = (total_kb - available_kb) // 1024
    except (OSError, ValueError):  # noqa: BLE001
        pass

    # CPU — Linux only (/proc/loadavg, 1-min load average normalized by CPU count)
    try:
        import os

        with open("/proc/loadavg") as f:
            load_1min = float(f.readline().split()[0])
        cpu_count = os.cpu_count() or 1
        # Normalize load average to percentage (capped at 100%)
        result["cpu_usage_pct"] = round(min(100.0, 100.0 * load_1min / cpu_count), 1)
    except (OSError, ValueError, IndexError):  # noqa: BLE001
        pass

    return result
