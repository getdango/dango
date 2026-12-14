"""dango/cli/commands/remote_mgmt.py

Remote server management commands: status, logs, ssh, query.

These commands are registered on the ``remote`` group defined in
``remote.py`` via ``@remote.command()`` decorators.  The parent module
triggers registration by importing this module at the bottom of ``remote.py``.
"""

from __future__ import annotations

import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any

import click
from rich.markup import escape

from dango.cli import console
from dango.cli.commands.remote import remote
from dango.cli.commands.remote_consts import _VENV_PYTHON
from dango.platform.cloud.backup import PROJECT_DIR as REMOTE_PROJECT_DIR
from dango.platform.cloud.service_logs import (
    LOG_SERVICES,
    NO_CONTAINER_MSG,
    build_log_command,
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _load_cloud_config_with_ip(ctx: click.Context) -> tuple[Any, Path]:
    """Load CloudConfig requiring droplet_ip, return (config, project_root).

    Raises:
        SystemExit: If no deployment or no droplet IP is configured.
    """
    from dango.cli.utils import require_project_context
    from dango.config.loader import ConfigLoader

    project_root: Path = require_project_context(ctx)
    loader = ConfigLoader(project_root)
    cloud_cfg = loader.load_cloud_config()

    if cloud_cfg is None or cloud_cfg.droplet_ip is None:
        console.print(
            "[red]Error:[/red] No cloud deployment found. "
            "Run [bold]dango deploy[/bold] to provision a server first."
        )
        raise SystemExit(1)

    return cloud_cfg, project_root


def _make_ssh_manager(cloud_cfg: Any, project_root: Path) -> Any:
    """Create SSHManager from CloudConfig, resolving ssh_key_path."""
    from dango.platform.cloud.ssh import SSHManager

    # Default known_hosts (~/.dango/known_hosts): the one file paramiko, rsync and
    # `remote ssh` all verify against.  Pins in <key dir>/known_hosts are still honoured.
    return SSHManager(key_path=_resolve_ssh_key_path(cloud_cfg, project_root))


def _resolve_ssh_key_path(cloud_cfg: Any, project_root: Path) -> Path:
    """Resolve SSH key path from CloudConfig relative to project root."""
    key_path = Path(cloud_cfg.ssh_key_path)
    if not key_path.is_absolute():
        key_path = project_root / key_path
    return key_path


def _format_bytes(size_bytes: int) -> str:
    """Format byte count as human-readable string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


# ---------------------------------------------------------------------------
# status command
# ---------------------------------------------------------------------------


@remote.command("status")
@click.pass_context
def remote_status(ctx: click.Context) -> None:
    """Show server status, resource usage, and deployment info.

    Connects to the remote server via SSH and collects CPU, RAM, disk,
    service status, DuckDB size, sync history, and version information.

    Example:
      dango remote status
    """
    from rich.panel import Panel
    from rich.table import Table

    from dango.cli.commands import backup_notices
    from dango.exceptions import CloudSSHError
    from dango.platform.cloud.provisioning import SIZE_TIERS
    from dango.platform.cloud.restore_pipeline_state import server_restore_notice
    from dango.platform.cloud.server_status import (
        check_latest_pypi_version,
        client_version_warning,
        collect_server_status,
        local_client_version,
    )
    from dango.platform.cloud.service_guard import guard_pending

    cloud_cfg, project_root = _load_cloud_config_with_ip(ctx)

    ssh = _make_ssh_manager(cloud_cfg, project_root)
    try:
        ssh.connect(cloud_cfg.droplet_ip)
    except Exception as exc:
        from dango.cli.commands.remote_power import POWER_ON_HINT, lookup_power_state

        state = lookup_power_state(cloud_cfg)
        if state == "off":
            console.print(f"[red]Error:[/red] Server is powered off. Run: {POWER_ON_HINT}")
        else:
            console.print(f"[red]Error:[/red] Failed to connect to server: {escape(str(exc))}")
            if state is None and cloud_cfg.provider != "byos":
                console.print(f"If the server is powered off: {POWER_ON_HINT}")
        raise SystemExit(1) from exc

    try:
        status = collect_server_status(ssh, cloud_cfg)
        backup_lines = backup_notices.backup_status_lines(ssh)
        site_stopped = any(
            s.name == "dango-web" and s.status in ("inactive", "failed") for s in status.services
        )
        work_pending = site_stopped and guard_pending(ssh)
        restore_notice = server_restore_notice(ssh, REMOTE_PROJECT_DIR)
    except CloudSSHError as exc:
        console.print(f"[red]Error:[/red] Could not read server status: {escape(str(exc))}")
        raise SystemExit(1) from exc
    finally:
        ssh.disconnect()

    latest_version = check_latest_pypi_version(certificate_hint=True)

    # --- Server info ---
    server_lines = [
        f"  IP: [bold]{cloud_cfg.droplet_ip}[/bold]",
    ]
    if cloud_cfg.provider != "byos":
        tier_info = ""
        for tier in SIZE_TIERS:
            if tier.slug == cloud_cfg.size:
                tier_info = f" ({tier.name}, ${tier.price_monthly}/mo)"
                break
        server_lines.append(f"  Region: {cloud_cfg.region}")
        server_lines.append(f"  Size: {cloud_cfg.size}{tier_info}")
    else:
        server_lines.append("  Provider: BYOS")
    if cloud_cfg.domain:
        server_lines.append(f"  Domain: {cloud_cfg.domain}")
    else:
        server_lines.append("  [yellow]HTTP only (unencrypted)[/yellow]")
        if cloud_cfg.provider == "byos":
            server_lines.append("  Web ports are open in ufw unless you restricted them.")
        else:
            server_lines.append("  Web access rules: dango remote firewall list")
        server_lines.append("  Enable HTTPS: dango remote domain set <domain>")
    console.print(Panel("\n".join(server_lines), title="Server", border_style="blue"))

    # --- Services ---
    if status.services:
        svc_table = Table(show_header=True, header_style="bold cyan", box=None)
        svc_table.add_column("Service", width=15)
        svc_table.add_column("Status", width=15)
        for svc in status.services:
            style = "green" if svc.status in ("running", "active") else "red"
            svc_table.add_row(svc.name, f"[{style}]{svc.status}[/{style}]")
        console.print(Panel(svc_table, title="Services", border_style="blue"))
    if site_stopped:
        console.print(
            "[red]The site is stopped:[/red] dango-web is not running, so the web app, "
            "dashboards and scheduled syncs are down."
        )
        if work_pending:
            console.print(
                "A push, restore or backup on the server is still running or did not finish; "
                "the server starts the site again by itself once that work stops. If none is "
                "running, start it now with: dango remote repair"
            )
        else:
            console.print("Start it with: dango remote repair")
    if restore_notice:
        console.print(f"[red]Restore not finished:[/red] {escape(restore_notice)}")

    # --- Resources ---
    resource_lines = []
    if status.cpu_usage_pct is not None:
        resource_lines.append(f"  CPU: {status.cpu_usage_pct}%")
    if status.ram_total_mb and status.ram_used_mb is not None:
        ram_pct = round(100 * status.ram_used_mb / status.ram_total_mb, 1)
        resource_lines.append(
            f"  RAM: {status.ram_used_mb} MB / {status.ram_total_mb} MB ({ram_pct}%)"
        )
    if status.disk_total_mb and status.disk_used_mb is not None:
        disk_pct = round(100 * status.disk_used_mb / status.disk_total_mb, 1)
        avail = f", {status.disk_available_mb} MB free" if status.disk_available_mb else ""
        resource_lines.append(
            f"  Disk: {status.disk_used_mb} MB / {status.disk_total_mb} MB ({disk_pct}%){avail}"
        )
    if resource_lines:
        console.print(Panel("\n".join(resource_lines), title="Resources", border_style="blue"))

    # --- Data ---
    data_lines = []
    if status.duckdb_size_bytes is not None:
        data_lines.append(f"  DuckDB: {_format_bytes(status.duckdb_size_bytes)}")
    if status.last_sync_per_source:
        data_lines.append("  Last sync:")
        for source, ts in sorted(status.last_sync_per_source.items()):
            data_lines.append(f"    {source}: {ts}")
    else:
        data_lines.append("  Last sync: N/A")
    if data_lines:
        console.print(Panel("\n".join(data_lines), title="Data", border_style="blue"))
    console.print(Panel("\n".join(backup_lines), title="Backups", border_style="blue"))

    # --- Versions ---
    version_lines = []
    installed = status.dango_version or "N/A"
    version_lines.append(f"  Installed: {installed}")
    version_lines.append(f"  Recorded: {status.server_recorded_version or 'unknown'}")
    version_lines.append(f"  Docker access: {status.docker_access}")
    version_lines.append(f"  Isolation: {status.isolation}")
    if latest_version:
        version_lines.append(f"  Latest (PyPI): {latest_version}")
        if status.dango_version and status.dango_version != latest_version:
            version_lines.append("  [yellow]Update available[/yellow]")
    console.print(Panel("\n".join(version_lines), title="Versions", border_style="blue"))
    if status.docker_access == "group (fallback)":
        console.print(
            "[yellow]Warning:[/yellow] This server could not enable the Docker helper and is "
            "using group access, which is less isolated. Run `dango remote upgrade` to retry."
        )
    elif status.docker_access == "none":
        console.print(
            "[red]Error:[/red] The dango service cannot reach Docker. "
            "Run `dango remote upgrade` to repair it."
        )
    client_warning = client_version_warning(status.server_recorded_version, local_client_version())
    if client_warning:
        console.print(f"[yellow]Warning:[/yellow] {client_warning}")

    # --- Last Deployment ---
    if status.deployed_git_commit or status.deployed_at:
        deploy_lines = []
        if status.deployed_git_commit:
            deploy_lines.append(f"  Commit: [bold]{status.deployed_git_commit[:8]}[/bold]")
        if status.deployed_git_branch:
            deploy_lines.append(f"  Branch: {status.deployed_git_branch}")
        if status.deployed_by:
            deploy_lines.append(f"  Deployer: {status.deployed_by}")
        if status.deployed_at:
            deploy_lines.append(f"  Time: {status.deployed_at}")
        if deploy_lines:
            console.print(
                Panel("\n".join(deploy_lines), title="Last Deployment", border_style="blue")
            )

    # --- Backup ---
    if status.last_backup:
        console.print(
            Panel(f"  Last backup: {status.last_backup}", title="Backup", border_style="blue")
        )
    else:
        console.print(
            Panel("  [yellow]No backups found[/yellow]", title="Backup", border_style="yellow")
        )

    # --- Droplets this project does not track (DigitalOcean only) ---
    if cloud_cfg.provider != "byos":
        from dango.cli.commands.orphan_notice import warn_untracked_droplets

        warn_untracked_droplets(project_root)


# ---------------------------------------------------------------------------
# history command
# ---------------------------------------------------------------------------


@remote.command("history")
@click.option("--limit", "-n", default=10, type=int, help="Number of entries to show.")
@click.pass_context
def remote_history(ctx: click.Context, limit: int) -> None:
    """Show deployment history.

    Connects to the remote server and retrieves the deployment journal,
    showing the most recent deployments with commit, branch, deployer,
    duration, and status.

    Example:
      dango remote history
      dango remote history -n 20
    """
    from rich.table import Table

    from dango.platform.cloud.deploy_journal import read_remote_journal

    if limit <= 0:
        console.print("[red]Error:[/red] --limit must be a positive integer.")
        raise SystemExit(1)

    cloud_cfg, project_root = _load_cloud_config_with_ip(ctx)
    ssh = _make_ssh_manager(cloud_cfg, project_root)

    try:
        ssh.connect(cloud_cfg.droplet_ip)
    except Exception as exc:
        console.print(f"[red]Error:[/red] Failed to connect to server: {escape(str(exc))}")
        raise SystemExit(1) from exc

    try:
        entries = read_remote_journal(ssh, limit=limit, raise_on_error=True)
    except Exception as exc:
        console.print(f"[red]Error:[/red] Failed to read deployment journal: {escape(str(exc))}")
        raise SystemExit(1) from exc
    finally:
        ssh.disconnect()

    if not entries:
        console.print("[yellow]No deployment history found.[/yellow]")
        return

    table = Table(show_header=True, header_style="bold cyan", box=None)
    table.add_column("Time", width=19)
    table.add_column("Commit", width=8)
    table.add_column("Branch", width=15)
    table.add_column("Deployer", width=25)
    table.add_column("Duration", width=8, justify="right")
    table.add_column("Status", width=8)

    for entry in entries:
        commit = entry.get("git_commit", "")
        short_commit = commit[:8] if commit else "-"
        branch = entry.get("git_branch") or "-"
        deployer = entry.get("deployer") or "-"
        dur = entry.get("duration_seconds", 0)
        duration = f"{dur:.0f}s" if dur < 60 else f"{dur / 60:.1f}m"
        success = entry.get("success", False)
        status_str = "[green]OK[/green]" if success else "[red]FAIL[/red]"
        timestamp = entry.get("timestamp") or "-"
        if timestamp != "-" and len(timestamp) > 19:
            timestamp = timestamp[:19]

        table.add_row(timestamp, short_commit, branch, deployer, duration, status_str)

    console.print(table)


# ---------------------------------------------------------------------------
# logs command
# ---------------------------------------------------------------------------


@remote.command("logs")
@click.option(
    "--service",
    type=click.Choice(list(LOG_SERVICES)),
    default="dango",
    help="Service to view logs for.",
)
@click.option("--tail", "tail_n", type=int, default=50, help="Number of log lines to show.")
@click.option("--follow", "-f", is_flag=True, help="Stream logs in real-time.")
@click.pass_context
def remote_logs(
    ctx: click.Context,
    service: str,
    tail_n: int,
    follow: bool,
) -> None:
    """View logs from a remote service.

    Connects via SSH and retrieves logs from the specified service.
    Use --follow/-f to stream logs in real-time (Ctrl+C to stop).

    Examples:
      dango remote logs
      dango remote logs --service caddy --tail 20
      dango remote logs -f
    """
    cloud_cfg, project_root = _load_cloud_config_with_ip(ctx)
    ssh = _make_ssh_manager(cloud_cfg, project_root)

    try:
        ssh.connect(cloud_cfg.droplet_ip)
    except Exception as exc:
        console.print(f"[red]Error:[/red] Failed to connect to server: {escape(str(exc))}")
        raise SystemExit(1) from exc

    try:
        cmd = build_log_command(ssh, service, tail_n, REMOTE_PROJECT_DIR, follow=follow)
    except Exception as exc:
        ssh.disconnect()
        console.print(f"[red]Error:[/red] Failed to locate {service} container: {escape(str(exc))}")
        raise SystemExit(1) from exc
    if cmd is None:
        ssh.disconnect()
        console.print(f"[red]Error:[/red] {NO_CONTAINER_MSG.format(service=service)}")
        raise SystemExit(1)

    if follow:
        try:
            _stream_ssh_command(ssh, cmd)
        finally:
            ssh.disconnect()
    else:
        try:
            result = ssh.exec_command(cmd)
            if result.stdout:
                console.print(result.stdout)
            if result.stderr:
                console.print(f"[dim]{result.stderr}[/dim]")
        except Exception as exc:
            console.print(f"[red]Error:[/red] Failed to retrieve logs: {escape(str(exc))}")
            raise SystemExit(1) from exc
        finally:
            ssh.disconnect()


def _stream_ssh_command(ssh: Any, command: str) -> None:
    """Stream SSH command output until Ctrl+C or EOF."""
    transport = ssh.get_transport()
    channel = None
    try:
        channel = transport.open_session()
        channel.exec_command(command)
        while not channel.exit_status_ready():
            if channel.recv_ready():
                sys.stdout.buffer.write(channel.recv(4096))
                sys.stdout.buffer.flush()
            elif channel.recv_stderr_ready():
                sys.stderr.buffer.write(channel.recv_stderr(4096))
                sys.stderr.buffer.flush()
            else:
                time.sleep(0.1)
        # Drain remaining output
        while channel.recv_ready():
            sys.stdout.buffer.write(channel.recv(4096))
        while channel.recv_stderr_ready():
            sys.stderr.buffer.write(channel.recv_stderr(4096))
        sys.stdout.buffer.flush()
        sys.stderr.buffer.flush()
    except KeyboardInterrupt:
        console.print("\n[dim]Log streaming stopped.[/dim]")
    finally:
        if channel is not None:
            channel.close()


# ---------------------------------------------------------------------------
# ssh command
# ---------------------------------------------------------------------------


@remote.command("ssh")
@click.pass_context
def remote_ssh(ctx: click.Context) -> None:
    """Open an interactive SSH session to the remote server.

    Replaces the current process with an SSH connection, providing full
    TTY support including tab completion and escape sequences.

    Example:
      dango remote ssh
    """
    cloud_cfg, project_root = _load_cloud_config_with_ip(ctx)

    from dango.exceptions import CloudSSHError
    from dango.platform.cloud.ssh import ensure_host_pinned, ssh_argv_path, ssh_config_path

    manager = _make_ssh_manager(cloud_cfg, project_root)
    key_path = manager.key_path
    known_hosts = manager.known_hosts_path
    try:
        # One argv element each.  ssh splits an unquoted UserKnownHostsFile value and
        # expands % and ${VAR} in it; a -i path containing % cannot be used at all.
        identity_arg = ssh_argv_path(key_path)
        known_hosts_arg = f'UserKnownHostsFile="{ssh_config_path(known_hosts)}"'
    except CloudSSHError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise click.Abort() from None

    if not key_path.exists():
        console.print(
            f"[red]Error:[/red] SSH key not found at [bold]{key_path}[/bold]. "
            "Re-provision or check your cloud config."
        )
        raise SystemExit(1)

    # OpenSSH reads only `known_hosts`: carry over a pin from the pre-1.0.14 file first so
    # accept-new never trusts a key anew for a host that is already pinned.
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    try:
        ensure_host_pinned(known_hosts, manager.legacy_known_hosts_paths, cloud_cfg.droplet_ip)
    except CloudSSHError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise click.Abort() from None

    args = [
        "ssh",
        "-i",
        identity_arg,
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        known_hosts_arg,
        f"root@{cloud_cfg.droplet_ip}",
    ]

    try:
        os.execvp("ssh", args)
    except FileNotFoundError:
        console.print(
            "[red]Error:[/red] SSH client not found. "
            "Ensure [bold]ssh[/bold] is installed and on your PATH."
        )
        raise SystemExit(1) from None


# ---------------------------------------------------------------------------
# query command
# ---------------------------------------------------------------------------

# Server-side Dango code runs as the service user from /, never as root in the project.
_AS_SERVICE_USER = "cd / && runuser -u dango --"
_AUTH_DB = "/srv/dango/project/.dango/auth.db"

# Python script executed on the remote server via SSH. Creates a temporary
# API key, calls /api/query on localhost, revokes the key, and prints the
# JSON response. This ensures the query goes through Dango's auth middleware,
# RBAC, sqlglot validation, and audit logging — instead of bypassing them
# with raw DuckDB access.
_QUERY_SCRIPT = r"""
import json, sys, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

sql = sys.argv[1]
timeout = int(sys.argv[2])

db = Path("{auth_db}")
if not db.exists():
    print(json.dumps({{"error": "Auth database not found"}}), file=sys.stderr)
    sys.exit(1)

# Lazy import dango modules (available in server venv)
from dango.auth.sessions import create_api_key, revoke_api_key
from dango.auth.database import list_users
from dango.auth.models import Role

users = list_users(db, active_only=True)
admin = next((u for u in users if u.role == Role.ADMIN), None)
if admin is None:
    print(json.dumps({{"error": "No active admin user found"}}), file=sys.stderr)
    sys.exit(1)

expires = datetime.now(timezone.utc) + timedelta(seconds=120)
ak = None
raw_key, ak = create_api_key(db, admin.id, "remote-query-temp", expires_at=expires)

try:
    payload = json.dumps({{"sql": sql}}).encode()
    req = urllib.request.Request(
        "http://localhost:8800/api/query",
        data=payload,
        headers={{
            "Content-Type": "application/json",
            "Authorization": f"Bearer {{raw_key}}",
            "X-Requested-With": "XMLHttpRequest",
        }},
    )
    resp = urllib.request.urlopen(req, timeout=timeout)
    print(resp.read().decode())
except urllib.error.HTTPError as e:
    body = e.read().decode()
    print(body, file=sys.stderr)
    sys.exit(1)
except Exception as e:
    print(json.dumps({{"error": "Query request failed"}}), file=sys.stderr)
    sys.exit(1)
finally:
    if ak is not None:
        revoke_api_key(db, ak.id)
"""


def _format_query_result(raw_json: str) -> str:
    """Format JSON query response as a readable table."""
    import json

    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return raw_json

    if "error" in data:
        return f"Error: {data['error']}"

    columns = data.get("columns", [])
    rows = data.get("rows", [])
    warning = data.get("warning")

    if not columns:
        return "OK (no results)"

    # Calculate column widths
    col_widths = [len(str(c)) for c in columns]
    for row in rows:
        for i, val in enumerate(row):
            if i < len(col_widths):
                col_widths[i] = max(col_widths[i], len(str(val)))

    # Build table
    header = " | ".join(str(c).ljust(w) for c, w in zip(columns, col_widths, strict=False))
    separator = "-+-".join("-" * w for w in col_widths)
    lines = [header, separator]
    for row in rows:
        line = " | ".join(str(v).ljust(w) for v, w in zip(row, col_widths, strict=False))
        lines.append(line)

    result = "\n".join(lines)
    result += f"\n({data.get('row_count', len(rows))} row(s))"
    if warning:
        result += f"\n⚠ {warning}"
    return result


@remote.command("query")
@click.argument("sql")
@click.option("--timeout", default=60, type=int, help="Query timeout in seconds.")
@click.pass_context
def remote_query(ctx: click.Context, sql: str, timeout: int) -> None:
    """Run a read-only SQL query against the remote DuckDB database.

    The query is executed through the Dango /api/query endpoint on the
    remote server, ensuring RBAC, sqlglot validation, and audit logging.

    Examples:
      dango remote query "SELECT count(*) FROM information_schema.tables"
      dango remote query "SELECT * FROM raw.my_table LIMIT 10" --timeout 120
    """
    cloud_cfg, project_root = _load_cloud_config_with_ip(ctx)
    ssh = _make_ssh_manager(cloud_cfg, project_root)

    try:
        ssh.connect(cloud_cfg.droplet_ip)
    except Exception as exc:
        console.print(f"[red]Error:[/red] Failed to connect to server: {escape(str(exc))}")
        raise SystemExit(1) from exc

    escaped_sql = shlex.quote(sql)
    script = _QUERY_SCRIPT.format(auth_db=_AUTH_DB)
    escaped_script = shlex.quote(script)
    cmd = f"{_AS_SERVICE_USER} {_VENV_PYTHON} -c {escaped_script} {escaped_sql} {timeout}"

    try:
        result = ssh.exec_command(cmd, timeout=timeout + 10, check=False)
        if result.success:
            if result.stdout:
                console.print(_format_query_result(result.stdout.strip()))
        else:
            if result.stderr:
                # Try to parse JSON error from the API
                import json

                try:
                    err = json.loads(result.stderr.strip())
                    msg = err.get("message") or err.get("error") or result.stderr.strip()
                except json.JSONDecodeError:
                    msg = result.stderr.strip()
                console.print(f"[red]Error:[/red] {msg}")
            else:
                console.print("[red]Error:[/red] Query failed with no error output.")
            raise SystemExit(1)
    except Exception as exc:
        if isinstance(exc, SystemExit):
            raise
        console.print(f"[red]Error:[/red] Query execution failed: {escape(str(exc))}")
        raise SystemExit(1) from exc
    finally:
        ssh.disconnect()
