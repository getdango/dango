"""dango/cli/commands/platform.py

Platform lifecycle commands (start, stop, status) and port helpers.
"""

from pathlib import Path
from typing import Any, NoReturn

import click
from rich.markup import escape

from dango.cli import console
from dango.logging import get_logger
from dango.platform.common.printed_errors import error_items, printable_error_text
from dango.utils.docker_hints import (
    DockerNotAvailableError,
    docker_binary_present,
    docker_guidance_lines,
)

logger = get_logger(__name__)


def _check_duplicate_ports(platform_config: object) -> None:
    """Check for duplicate port configuration."""
    ports = {
        "Web UI": platform_config.port,
        "Metabase": platform_config.metabase_port,
        "dbt docs": platform_config.dbt_docs_port,
    }

    # Find duplicates
    port_to_services = {}
    for service, port in ports.items():
        if port not in port_to_services:
            port_to_services[port] = []
        port_to_services[port].append(service)

    # Check for conflicts
    duplicates = {
        port: services for port, services in port_to_services.items() if len(services) > 1
    }

    if duplicates:
        console.print("[red]✗ Duplicate port configuration detected:[/red]\n")

        for port, services in duplicates.items():
            console.print(f"  [yellow]Port {port}[/yellow] is configured for multiple services:")
            for service in services:
                console.print(f"    • {service}")

        console.print()
        console.print(
            "[bold]To fix:[/bold] Edit [cyan].dango/project.yml[/cyan] and use different ports\n"
        )
        console.print("  [dim]platform:[/dim]")
        console.print(f"    [cyan]port: {platform_config.port}[/cyan]           # Web UI")
        console.print(
            f"    [cyan]metabase_port: {platform_config.metabase_port + 1 if platform_config.metabase_port == platform_config.port else platform_config.metabase_port}[/cyan]  # Metabase"
        )
        console.print(
            f"    [cyan]dbt_docs_port: {platform_config.dbt_docs_port + 2 if platform_config.dbt_docs_port in [platform_config.port, platform_config.metabase_port] else platform_config.dbt_docs_port}[/cyan]  # dbt docs"
        )
        console.print()

        raise click.Abort()


def _check_docker_ports(platform_config: object) -> None:
    """Check if Docker service ports are available."""
    import socket
    import subprocess

    ports_to_check = [
        (platform_config.metabase_port, "Metabase", "metabase_port"),
        (platform_config.dbt_docs_port, "dbt docs", "dbt_docs_port"),
    ]

    conflicts = []

    for port, service_name, config_key in ports_to_check:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        port_available = sock.connect_ex(("127.0.0.1", port)) != 0
        sock.close()

        if not port_available:
            # Port is in use - find what's using it
            process_info = None
            try:
                result = subprocess.run(
                    ["lsof", "-ti", f":{port}"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    encoding="utf-8",
                    errors="replace",
                )

                if result.returncode == 0 and result.stdout.strip():
                    pid = result.stdout.strip().split("\n")[0]

                    # Get process command
                    cmd_result = subprocess.run(
                        ["ps", "-p", pid, "-o", "command="],
                        capture_output=True,
                        text=True,
                        timeout=2,
                        encoding="utf-8",
                        errors="replace",
                    )

                    if cmd_result.returncode == 0:
                        process_info = cmd_result.stdout.strip()
                        if len(process_info) > 60:
                            process_info = process_info[:57] + "..."
            except Exception:
                logger.debug("port_process_lookup_failed", port=port, exc_info=True)

            conflicts.append((port, service_name, config_key, process_info))

    if conflicts:
        console.print("[red]✗ Port conflicts detected:[/red]\n")

        for port, service_name, _config_key, process_info in conflicts:
            console.print(f"  [yellow]Port {port}[/yellow] ({service_name}) is already in use")
            if process_info:
                console.print(f"    [dim]Used by: {process_info}[/dim]")

        console.print()
        console.print(
            "  [bold yellow]→ If you have a previous Dango instance running, "
            "run [cyan]dango stop[/cyan] first.[/bold yellow]\n"
        )
        console.print("[bold]Other options:[/bold]\n")
        console.print("[bold]Option 1:[/bold] Stop the conflicting process(es)")
        from dango.cli.helpers.start_guard import port_cleanup_lines

        for line in port_cleanup_lines([conflicts[0][0]]):
            console.print(f"  [cyan]{line}[/cyan]")
        console.print()

        console.print("[bold]Option 2:[/bold] Change ports in [cyan].dango/project.yml[/cyan]")
        console.print("  [dim]platform:[/dim]")
        for port, _service_name, config_key, _ in conflicts:
            console.print(f"    [cyan]{config_key}: {port + 1}[/cyan]  # Change from {port}")
        console.print()

        raise click.Abort()


def _abort_port_in_use_without_lookup(project_root: Path, port: int) -> NoReturn:
    """Abort `start` on a busy port when `lsof`/`ps` cannot run (Windows); stop nothing.

    Only ``web.pid`` with a matching process start time counts as this project's own server.
    """
    from dango.cli.helpers.process_manager import read_pid_record_for_project
    from dango.cli.helpers.start_guard import print_server_already_running
    from dango.utils.process import is_process_running

    record = read_pid_record_for_project(project_root)
    if (
        record is not None
        and record.start_time is not None
        and is_process_running(record.pid, expected_start_time=record.start_time)
    ):
        print_server_already_running(record.pid)
    else:
        console.print(
            f"[red]Error:[/red] Port {port} is in use, "
            "and Dango could not identify the program using it."
        )
        console.print(
            "Nothing was stopped. Close that program (it may be another project's Dango), "
            "or set a different [cyan]platform.port[/cyan] in .dango/project.yml."
        )
    console.print()
    raise click.Abort()


def print_collection_repair(console_out: Any, import_result: dict[str, Any] | None) -> None:
    """State what collection import/repair did; silent when nothing needed doing."""
    repair = (import_result or {}).get("collection_repair") or {}
    for action in repair.get("planned") or []:
        console_out.print(f"[dim]Would {escape(str(action))}[/dim]")
    archived = repair.get("archived", 0)
    if archived:
        report = repair.get("report_path") or ".dango/state/metabase_collection_repair.json"
        console_out.print(
            f"[green]✓[/green] Archived {archived} empty duplicate Metabase collection(s) "
            f"(nothing deleted; report: {report})"
        )
    ambiguous = repair.get("ambiguous_ids") or []
    if ambiguous:
        console_out.print(
            f"[yellow]⚠[/yellow]  Duplicate Metabase collections with content were left "
            f"untouched (IDs {ambiguous}); see .dango/state/metabase_collection_repair.json"
        )
    elif repair.get("errors"):
        console_out.print(
            "[yellow]⚠[/yellow]  Metabase collection repair is incomplete and will retry on the "
            "next start (details in .dango/state/metabase_collection_repair.json)"
        )


def _print_metabase_skipped(setup_result: dict[str, Any]) -> None:
    """Tell the user Metabase setup was skipped, why, and the verified way to fix it."""
    console.print("[yellow]⚠[/yellow] Metabase was not set up")
    console.print(f"[dim]  {setup_result.get('skip_reason', 'No usable admin email.')}[/dim]")
    console.print(
        "[dim]  To fix: dango auth add-user you@yourcompany.com --role admin --password[/dim]"
    )
    console.print("[dim]  then: DANGO_ADMIN_EMAIL=you@yourcompany.com dango start[/dim]")


def _load_project_env_or_abort(project_root: Path) -> None:
    """Load the project ``.env`` for ``dango start``; a file that cannot be read aborts."""
    from dango.platform.common.startup_prologue import (
        LOCAL_START_RESERVED_ENV,
        LOCAL_START_RESERVED_PREFIXES,
        describe_env_load_error,
        load_project_env,
    )

    env_file = escape(str(project_root / ".env"))
    try:
        ignored = load_project_env(
            project_root,
            skip=LOCAL_START_RESERVED_ENV,
            skip_prefixes=LOCAL_START_RESERVED_PREFIXES,
        )
    except (UnicodeDecodeError, ValueError, OSError) as exc:
        reason, hint = describe_env_load_error(exc, "start")
        console.print(f"[red]Cannot read {env_file}:[/red] {escape(reason)}")
        if hint:
            console.print(f"[dim]{escape(hint)}[/dim]")
        raise click.Abort() from exc
    if ignored:
        console.print(
            f"[dim]Ignoring {', '.join(ignored)} in .env: 'dango start' does not take these "
            "from the file (set them in your shell if you need them).[/dim]"
        )
        console.print()


@click.command()
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompts")
@click.pass_context
def start(ctx: click.Context, yes: bool) -> None:
    """
    Start all Dango data platform services.

    Starts:
      - FastAPI backend (Web UI and API)
      - Metabase (BI dashboards)
      - dbt-docs (documentation server)
      - File watcher (if enabled)

    Access platform at http://localhost:<port> (default: 8800)
    Change port in .dango/project.yml under platform.port
    """
    from dango.config import ConfigLoader
    from dango.exceptions import DockerIdentityCollisionError, format_structured_error
    from dango.platform.common.metabase_credential_migration import (
        complete_metabase_credential_migration,
    )
    from dango.platform.common.startup import (
        apply_metabase_duckdb_lock_if_needed,
        check_duckdb_version_alignment,
        ensure_dbt_schemas,
        ensure_duckdb_driver,
        import_dashboards,
        rotate_logs,
        run_pending_migrations,
        setup_metabase_if_needed,
        start_docker_services,
    )

    from ..helpers.process_manager import ServerAlreadyRunningError, start_fastapi_server
    from ..helpers.start_guard import (
        StartedServices,
        abort_if_server_running,
        abort_if_warehouse_locked,
        port_cleanup_lines,
        print_server_already_running,
        roll_back_started,
    )
    from ..scaffold import enforce_scaffold
    from ..utils import check_v01x_project, require_project_context

    check_v01x_project()

    console.print("🍡 [bold]Starting Dango Platform...[/bold]")
    console.print()

    started = StartedServices()  # what a failure below may stop again
    project_root = Path()  # replaced below, before anything can be started
    try:
        project_root = require_project_context(ctx)

        # Load .env first: the server, scheduler and scripts started below inherit it.
        _load_project_env_or_abort(project_root)

        enforce_scaffold(project_root, "start", assume_yes=yes)

        # Detect stale PID file from a previous crash
        from ..helpers.process_manager import read_pid_file, remove_pid_file

        stale_pid = read_pid_file(project_root)
        if stale_pid is not None:
            from dango.utils.process import pid_alive

            # Alive (including another user's process, EPERM): an existing server may be
            # running, the port check will catch it. Dead: stale PID file.
            if not pid_alive(stale_pid):
                console.print("  Server was stopped. Restarting...")
                remove_pid_file(project_root)
                console.print()

        # Guard rail: inform if this looks like a cloned project
        sources_file = project_root / ".dango" / "sources.yml"
        dango_db = project_root / ".dango" / "dango.db"
        warehouse = project_root / "data" / "warehouse.duckdb"
        if sources_file.exists() and not dango_db.exists() and not warehouse.exists():
            console.print(
                "[yellow]  This looks like a cloned project. "
                "Run `dango sync` to load data before starting.[/yellow]"
            )
            console.print()

        # Load project config
        config_loader = ConfigLoader(project_root)
        config = config_loader.load_config()
        project_name = config.project.name
        platform_config = config.platform

        # Version alignment check — abort early if Python DuckDB ≠ driver major.minor
        # Must run BEFORE any DuckDB write operations (migrations, schema setup)
        # because write mode auto-migrates the file format irreversibly.
        try:
            check_duckdb_version_alignment()
        except Exception as version_exc:
            from dango.exceptions import VersionMismatchError

            if isinstance(version_exc, VersionMismatchError):
                console.print(f"[red]❌ DuckDB version mismatch:[/red] {escape(str(version_exc))}")
                raise click.Abort() from version_exc
            raise

        # Rotate JSONL logs (never-fail)
        rotate_logs(project_root)

        # Auto-migrate databases
        try:
            migration_results = run_pending_migrations(project_root)
            for migration_db_name, migration_applied in migration_results.items():
                if migration_applied:
                    console.print(
                        f"  Applied {len(migration_applied)} migration(s) to {migration_db_name}"
                    )
        except Exception as migration_exc:
            from dango.exceptions import MigrationError

            if isinstance(migration_exc, MigrationError):
                console.print(f"[red]Migration error:[/red] {escape(str(migration_exc))}")
                raise click.Abort() from migration_exc
            raise

        # Clean up stale dbt lock from crashed process
        from dango.platform.common.startup import cleanup_stale_dbt_lock

        if cleanup_stale_dbt_lock(project_root):
            console.print("[yellow]⚠[/yellow] Removed stale dbt lock from crashed process")

        # Ensure all dbt schemas exist (for Metabase visibility)
        try:
            ensure_dbt_schemas(project_root)
        except Exception as schema_exc:
            abort_if_warehouse_locked(schema_exc, project_root)
            raise

        # Get port from config
        port = platform_config.port
        base_url = f"http://localhost:{port}"

        # Check if port is available
        import socket
        import subprocess

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        port_available = sock.connect_ex(("127.0.0.1", port)) != 0
        sock.close()

        if port_available:
            # The server may be running on another port (platform.port was changed).
            abort_if_server_running(project_root)

        if not port_available:
            # Port is in use - check if it's a zombie Dango process
            console.print(f"[yellow]⚠[/yellow]  Port {port} is already in use")
            console.print()

            # Try to find and kill zombie processes
            try:
                try:
                    result = subprocess.run(
                        ["lsof", "-ti", f":{port}"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        encoding="utf-8",
                        errors="replace",
                    )
                except OSError:
                    _abort_port_in_use_without_lookup(project_root, port)

                if result.returncode == 0 and result.stdout.strip():
                    pids = result.stdout.strip().split("\n")

                    from dango.cli.helpers.process_manager import (
                        read_pid_record_for_project,
                    )
                    from dango.utils.process import is_process_running

                    # Identity-verified against THIS project's own previously-recorded
                    # server (PID + start time, see 1.0.8-OPS-1) — a bare command-line
                    # match only tells us "some Dango process," not "my process."
                    my_record = read_pid_record_for_project(project_root)

                    # Check each process to see if it's a Dango process, and — for
                    # ones that are — whether it's confirmed as this project's own
                    # (own_pids) or a Dango process this project doesn't recognize as
                    # its own (foreign_dango_pids, e.g. a different project's server).
                    own_pids = []
                    foreign_dango_pids = []
                    other_pids = []

                    for proc_pid in pids:
                        try:
                            proc_pid = int(proc_pid.strip())

                            # Get process command line to verify it's Dango
                            cmd_result = subprocess.run(
                                ["ps", "-p", str(proc_pid), "-o", "command="],
                                capture_output=True,
                                text=True,
                                timeout=2,
                                encoding="utf-8",
                                errors="replace",
                            )

                            if cmd_result.returncode == 0:
                                cmd_line = cmd_result.stdout.strip()

                                # Check if it's a Dango uvicorn process
                                if "uvicorn" in cmd_line and "dango.web.app" in cmd_line:
                                    if (
                                        my_record is not None
                                        and proc_pid == my_record.pid
                                        and is_process_running(proc_pid, my_record.start_time)
                                    ):
                                        own_pids.append(proc_pid)
                                    else:
                                        foreign_dango_pids.append((proc_pid, cmd_line))
                                else:
                                    other_pids.append((proc_pid, cmd_line))
                        except OSError:  # `ps` cannot run
                            _abort_port_in_use_without_lookup(project_root, port)
                        except (ValueError, Exception):
                            continue

                    # Only auto-kill this project's own previously-recorded process
                    if own_pids:
                        console.print(
                            f"[dim]Found {len(own_pids)} Dango process(es) using port {port}[/dim]"
                        )
                        console.print("[dim]Attempting to stop zombie Dango processes...[/dim]")
                        console.print()

                        from dango.utils.process import kill_process

                        killed_any = False
                        for proc_pid in own_pids:
                            if kill_process(
                                proc_pid, timeout=5, expected_start_time=my_record.start_time
                            ):
                                killed_any = True
                                console.print(f"[green]✓[/green] Stopped Dango process {proc_pid}")

                        if killed_any:
                            console.print()
                            console.print(
                                f"[green]✓[/green] Cleared port {port}, retrying start..."
                            )
                            console.print()
                            # Recheck port availability
                            import time

                            time.sleep(1)  # Give processes time to clean up
                            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                            port_available = sock.connect_ex(("127.0.0.1", port)) != 0
                            sock.close()

                            if not port_available:
                                console.print(
                                    f"[red]✗[/red] Port {port} is still in use after cleanup"
                                )
                                console.print()
                                console.print("[bold]Options:[/bold]")
                                console.print("  1. Wait a few seconds and try again")
                                console.print(
                                    "  2. Change Dango's port in [cyan].dango/project.yml[/cyan]"
                                )
                                console.print()
                                raise click.Abort()
                        else:
                            console.print(
                                f"[red]✗[/red] Could not automatically stop Dango processes on port {port}"
                            )
                            console.print()
                            console.print("[bold]Options:[/bold]")
                            console.print("  1. Wait a few seconds and try again")
                            console.print(
                                "  2. Change Dango's port in [cyan].dango/project.yml[/cyan]"
                            )
                            console.print()
                            raise click.Abort()

                    # Refuse to kill Dango processes that aren't confirmed as this
                    # project's own — could be a different project's live server, or
                    # this project's own server but with the recorded PID reused by
                    # an unrelated process (see is_process_running()'s docstring)
                    elif foreign_dango_pids:
                        console.print(
                            f"[red]✗[/red] Port {port} is in use by a Dango process from a "
                            f"different project (or one this project doesn't recognize as its own):"
                        )
                        console.print()
                        for proc_pid, cmd_line in foreign_dango_pids:
                            # Truncate long command lines
                            display_cmd = cmd_line if len(cmd_line) <= 60 else cmd_line[:57] + "..."
                            console.print(f"  [dim]PID {proc_pid}:[/dim] {display_cmd}")
                        console.print()
                        console.print(
                            "[yellow]⚠  Refusing to stop a process that isn't confirmed as this "
                            "project's own.[/yellow]"
                        )
                        console.print()
                        console.print("[bold]Option 1: Stop the other project[/bold]")
                        console.print(
                            "  If you know which project this is, run [cyan]dango stop[/cyan] "
                            "from its directory, or [cyan]kill <PID>[/cyan] above"
                        )
                        console.print()
                        console.print("[bold]Option 2: Change this project's port[/bold]")
                        console.print("  Edit [cyan].dango/project.yml[/cyan]:")
                        console.print("[dim]  platform:[/dim]")
                        console.print(
                            f"[dim]    port: 9000  # Change from {port} to any free port[/dim]"
                        )
                        console.print()
                        raise click.Abort()

                    # Warn about non-Dango processes and refuse to continue
                    elif other_pids:
                        console.print(
                            f"[red]✗[/red] Port {port} is in use by non-Dango process(es):"
                        )
                        console.print()
                        for proc_pid, cmd_line in other_pids:
                            # Truncate long command lines
                            display_cmd = cmd_line if len(cmd_line) <= 60 else cmd_line[:57] + "..."
                            console.print(f"  [dim]PID {proc_pid}:[/dim] {display_cmd}")
                        console.print()
                        console.print("[yellow]⚠  Refusing to kill non-Dango processes.[/yellow]")
                        console.print()
                        console.print("[bold]Option 1: Kill the process manually[/bold]")
                        if len(other_pids) == 1:
                            console.print(f"  [cyan]kill {other_pids[0][0]}[/cyan]")
                        else:
                            pids_str = " ".join(str(pid) for pid, _ in other_pids)
                            console.print(f"  [cyan]kill {pids_str}[/cyan]")
                        console.print()
                        console.print("[bold]Option 2: Change Dango's port[/bold]")
                        console.print("  Edit [cyan].dango/project.yml[/cyan]:")
                        console.print("[dim]  platform:[/dim]")
                        console.print(
                            f"[dim]    port: 9000  # Change from {port} to any free port[/dim]"
                        )
                        console.print()
                        raise click.Abort()
                    else:
                        # No processes found (might have exited between checks)
                        console.print(f"[red]✗[/red] Port {port} is in use but process not found")
                        console.print()
                        console.print("[bold]Options:[/bold]")
                        console.print("  1. Wait a few seconds and try again")
                        console.print("  2. Change Dango's port in [cyan].dango/project.yml[/cyan]")
                        console.print()
                        raise click.Abort()
            except subprocess.TimeoutExpired:
                console.print(f"[red]✗[/red] Timeout checking port {port}")
                console.print()
                raise click.Abort() from None

        console.print(f"[dim]Using port {port} (change in .dango/project.yml if needed)[/dim]")
        console.print()

        # Check for duplicate port configuration
        _check_duplicate_ports(platform_config)

        # Auto-clean orphaned Docker containers from previous Dango session
        # (skipped with the compose helper: dango-web is systemd-managed and `up` is idempotent)
        from dango.platform import compose_exec

        if not compose_exec.uses_helper():
            try:
                from dango.platform.docker import get_compose_project_name

                compose_project = get_compose_project_name(project_root)
                result = subprocess.run(
                    [
                        "docker",
                        "ps",
                        "-q",
                        "--filter",
                        f"label=com.docker.compose.project={compose_project}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    encoding="utf-8",
                    errors="replace",
                )
                if result.returncode == 0 and result.stdout.strip():
                    container_ids = [c for c in result.stdout.strip().split("\n") if c]
                    console.print(
                        f"[yellow]⚠[/yellow]  Found {len(container_ids)} orphaned Docker "
                        f"container(s) from a previous session of this project, cleaning up..."
                    )
                    from dango.platform import DockerManager

                    manager = DockerManager(project_root)
                    manager.stop_services()
                    manager.stop_all_dango_containers()
                    console.print()
            except Exception:
                logger.debug("orphan_docker_cleanup_failed")

        # Check Docker service ports (Metabase and dbt-docs)
        _check_docker_ports(platform_config)

        # Ensure DuckDB driver is present (download if missing)
        driver_path = project_root / "metabase-plugins" / "duckdb.metabase-driver.jar"
        if not driver_path.exists():
            console.print("[yellow]⚠ DuckDB driver not found, downloading now...[/yellow]")
            console.print()
        try:
            ensure_duckdb_driver(project_root)
            if not driver_path.exists():
                # Was missing but now downloaded
                pass
            else:
                driver_size_mb = driver_path.stat().st_size // 1024 // 1024
                console.print(f"[green]✓[/green] DuckDB driver ready ({driver_size_mb}MB)")
                console.print()
        except RuntimeError as e:
            from dango.utils.driver import (
                DriverCertificateError,
                DriverFilesystemError,
                DriverIntegrityError,
            )
            from dango.utils.tls_errors import print_certificate_guidance

            if isinstance(e, DriverIntegrityError):
                console.print("[red]❌ DuckDB driver integrity verification failed[/red]")
            elif isinstance(e, DriverFilesystemError):
                console.print("[red]❌ Could not write the DuckDB driver locally[/red]")
                console.print(f"  {escape(str(e))}")
            elif isinstance(e, DriverCertificateError):
                console.print(
                    "[red]❌ DuckDB driver download failed certificate verification[/red]"
                )
                print_certificate_guidance(console)
            else:
                console.print("[red]❌ Failed to download DuckDB driver[/red]")
            console.print()
            console.print("[bold]This is required for Metabase to connect to DuckDB.[/bold]")
            console.print()
            console.print("[bold]To fix:[/bold]")
            if isinstance(e, DriverFilesystemError):
                console.print("  1. Check that metabase-plugins/ is writable by your user")
            elif isinstance(e, DriverCertificateError):
                console.print("  1. Follow the certificate guidance above")
            else:
                console.print("  1. Check your internet connection")
            console.print("  2. Try running '[cyan]dango start[/cyan]' again")
            console.print("  3. Or manually download from:")
            console.print("     https://github.com/motherduckdb/metabase_duckdb_driver/releases")
            console.print(f"     Save as: {driver_path}")
            console.print()
            raise click.Abort() from e

        # Start Docker services (Metabase, dbt-docs) — includes daemon check + port check
        console.print("[cyan]Starting Docker services...[/cyan]")
        try:
            started.containers = True  # set first: a failure part-way leaves containers
            start_docker_services(project_root)
            console.print("[green]✓[/green] Docker services started")
        except RuntimeError as e:
            err_msg = str(e)
            if isinstance(e, DockerNotAvailableError) or "Docker daemon is not running" in err_msg:
                binary_present = (
                    e.binary_present if isinstance(e, DockerNotAvailableError) else True
                )
                console.print(
                    "[red]❌ Error: Docker is not available[/red]"
                    if not binary_present
                    else "[red]❌ Error: Docker daemon is not running[/red]"
                )
                console.print()
                console.print("Dango requires Docker to run Metabase and other services.")
                console.print()
                for line in docker_guidance_lines(binary_present=binary_present):
                    console.print(f"  {escape(line)}")
                console.print("  Then run '[cyan]dango start[/cyan]' again.")
            elif "ports are still in use" in err_msg:
                console.print("[red]❌ Error: Required ports are still in use[/red]")
                console.print()
                console.print("[bold]Manual cleanup required:[/bold]")
                docker_ports = [platform_config.metabase_port, platform_config.dbt_docs_port]
                for line in port_cleanup_lines(docker_ports):
                    console.print(f"  {line}")
            else:
                console.print("[red]❌ Docker services failed to start[/red]")
                console.print()
                console.print("Dango requires Docker services (Metabase + dbt-docs) to function.")
                console.print()
                console.print("[bold]Troubleshooting:[/bold]")
                console.print("  1. Check Docker logs: '[cyan]docker ps -a[/cyan]'")
                console.print("  2. Try again: '[cyan]dango start[/cyan]'")
            console.print()
            raise click.Abort() from e

        # Docker assigns/repairs the persisted project ID during service start.
        # Apply the additive local-artifact protections for direct-pip users
        # too.  This must not prevent a project from starting.
        try:
            from dango.config.credentials import ensure_sensitive_artifact_gitignores

            if ensure_sensitive_artifact_gitignores(project_root):
                console.print(
                    "[dim]Added sensitive local-artifact ignore rules to .gitignore.[/dim]"
                )
        except Exception:
            console.print(
                "[yellow]⚠[/yellow] Could not update .gitignore with sensitive local-artifact "
                "rules. Dango will retry safely on the next start."
            )

        from dango.security.legacy_backup_artifacts import legacy_backup_artifact_warning

        if warning := legacy_backup_artifact_warning(project_root):
            console.print(f"[yellow]⚠[/yellow] {warning}")

        # The migration below and the dashboard import further down authenticate to
        # Metabase, which is still booting right after `docker compose up -d`.
        try:
            from dango.platform.common.startup import (
                metabase_startup_work_pending,
                wait_for_metabase_if_needed,
            )

            if metabase_startup_work_pending(project_root):
                console.print("[dim]Waiting for Metabase to be ready...[/dim]")
            if wait_for_metabase_if_needed(project_root) is False:
                console.print(
                    "[yellow]⚠[/yellow] Metabase was not ready after 120s; credential "
                    "migration and dashboard import will retry on the next start."
                )
        except Exception:
            logger.debug("metabase_ready_wait_failed", exc_info=True)

        # Complete a pending legacy credential migration only after that identity
        # exists, and before setup decides whether Metabase needs configuration.
        try:
            credential_migration = complete_metabase_credential_migration(project_root)
            if credential_migration.get("status") == "failed_non_destructive":
                from dango.platform.common.metabase_credential_migration import (
                    describe_migration_failure,
                )

                message, _retryable = describe_migration_failure(credential_migration)
                repaired = False
                needs_repair = credential_migration.get("reason") in (
                    "current_credential_not_accepted",
                    "credential_recovery_pending",
                )
                if needs_repair:
                    from dango.platform.common.metabase_admin_repair import (
                        describe_repair_outcome,
                        repair_admin_credential,
                    )

                    console.print(
                        "[dim]Restoring Metabase admin access (Metabase restarts briefly; "
                        "no data is changed)...[/dim]"
                    )
                    repair = repair_admin_credential(project_root)
                    repaired = repair.get("status") == "repaired"
                    if repaired:
                        console.print("[green]✓[/green] Metabase admin access restored.")
                if not repaired:
                    console.print(f"[yellow]⚠[/yellow] {message}")
                    if needs_repair:
                        console.print(
                            f"[dim]{describe_repair_outcome(repair)} "
                            'Run "dango metabase repair-admin" to try again.[/dim]'
                        )
        except Exception:
            console.print(
                "[yellow]⚠[/yellow] Metabase credential migration is incomplete; "
                "existing configuration is unchanged and will retry on the next start."
            )

        # Metabase auto-setup (first-time only)
        console.print()
        console.print("[cyan]Checking Metabase setup...[/cyan]")
        metabase_configured = False
        organization = getattr(config.project, "organization", None)
        credentials_file = project_root / ".dango" / "metabase.yml"
        if not credentials_file.exists():
            console.print("[dim]First time setup detected...[/dim]")
        try:
            setup_result = setup_metabase_if_needed(project_root, project_name, organization)
            if setup_result.get("already_configured"):
                console.print("[green]✓[/green] Metabase already configured")
                metabase_configured = True
            elif setup_result.get("skipped"):
                _print_metabase_skipped(setup_result)
                metabase_configured = False
            elif setup_result.get("success"):
                console.print("[green]✓[/green] Metabase configured automatically")
                if setup_result.get("collections_created"):
                    console.print(
                        f"[dim]  Collections: {', '.join(setup_result['collections_created'])}[/dim]"
                    )
                metabase_configured = True
            else:
                # Setup did not finish; the platform still starts. The report says whether
                # the warehouse connection succeeded (it does not always).
                from dango.platform.common.metabase_setup_report import (
                    metabase_setup_failure_lines,
                )

                for line in metabase_setup_failure_lines(
                    project_root, setup_result, platform_config.metabase_port
                ):
                    console.print(line)
                metabase_configured = True  # Allow platform to start
        except RuntimeError as e:
            # Metabase setup raised — stop Docker and show troubleshooting
            console.print()
            console.print("[red]❌ Critical error: Cannot connect Metabase to DuckDB[/red]")
            console.print()
            console.print("[yellow]Rolling back: Stopping Docker services...[/yellow]")
            from dango.platform import DockerManager

            DockerManager(project_root).stop_services()
            console.print()
            console.print("[bold]All services have been stopped.[/bold]")
            console.print()
            console.print("[bold]Troubleshooting:[/bold]")
            console.print("  1. Check if DuckDB file exists: data/warehouse.duckdb")
            console.print("  2. Verify DuckDB driver: metabase-plugins/duckdb.metabase-driver.jar")
            console.print(
                "  3. Check Metabase logs: '[cyan]docker logs $(docker ps -q -f name=metabase)[/cyan]'"
            )
            console.print("  4. Try again: '[cyan]dango start[/cyan]'")
            console.print()
            raise click.Abort() from e

        # Restrict Metabase's DuckDB connection to the warehouse file (once; non-fatal).
        if metabase_configured:
            try:
                apply_metabase_duckdb_lock_if_needed(project_root)
            except Exception:
                logger.debug("metabase_duckdb_lock_failed", exc_info=True)

        # Import dashboards (if any exist)
        try:
            import_result = import_dashboards(project_root)
            if import_result is not None:
                console.print()
                console.print("[cyan]Importing dashboards...[/cyan]")
                if import_result.get("imported"):
                    console.print(
                        f"[green]✓[/green] Imported {len(import_result['imported'])} dashboard(s)"
                    )
                elif import_result.get("skipped"):
                    console.print("[dim]✓ All dashboards already imported[/dim]")
                print_collection_repair(console, import_result)
                import_errors = error_items(import_result.get("errors"))
                if import_errors:
                    console.print(
                        f"[yellow]⚠[/yellow]  Dashboard import incomplete: "
                        f"{printable_error_text(project_root, import_errors[0])}"
                    )
        except Exception as e:
            console.print(f"[yellow]⚠[/yellow]  Dashboard import failed: {escape(str(e))}")

        console.print()

        # Start FastAPI backend (critical - must succeed)
        console.print("[cyan]Starting Web UI backend...[/cyan]")
        fastapi_pid = None
        try:
            fastapi_pid = start_fastapi_server(project_root, host="127.0.0.1", port=port)
            started.web = True
            console.print(f"[green]✓[/green] Web UI started (PID {fastapi_pid})")
            console.print()
        except ServerAlreadyRunningError as e:
            # Recorded by another start while this one ran: it is using the containers.
            print_server_already_running(e.pid)
            console.print()
            raise click.Abort() from e
        except RuntimeError as e:
            # FastAPI failed - roll back Docker services
            from dango.platform import DockerManager

            console.print(f"[red]❌ Web UI failed to start:[/red] {escape(str(e))}")
            console.print()
            console.print("[yellow]Rolling back: Stopping Docker services...[/yellow]")
            DockerManager(project_root).stop_services()
            console.print()
            console.print("[bold]All services have been stopped.[/bold]")
            console.print("Fix the issue above and run '[cyan]dango start[/cyan]' again.")
            console.print()
            raise click.Abort() from e

        # Kill orphaned watcher processes (non-critical — runs regardless of auto_sync
        # because orphans from a previous session with auto_sync=true may still exist)
        try:
            from dango.platform.watcher_lifecycle import kill_orphan_watchers

            orphans_killed = kill_orphan_watchers(project_root)
            if orphans_killed:
                console.print(f"[yellow]⚠[/yellow] Killed {orphans_killed} orphaned watcher(s)")
        except Exception:
            logger.debug("orphan_watcher_cleanup_failed", exc_info=True)

        # Start file watcher if auto-sync is enabled (non-critical - can continue without it)
        if platform_config.auto_sync:
            console.print("[cyan]Starting file watcher...[/cyan]")
            try:
                from dango.platform.watcher_lifecycle import (
                    start_file_watcher,
                    stop_file_watcher,
                )

                stop_file_watcher(project_root)  # Clean up any orphaned watcher
                watcher_pid = start_file_watcher(project_root)
                started.watcher = True
                console.print(f"[green]✓[/green] File watcher started (PID {watcher_pid})")

                # Show what's being watched
                watch_dirs = ", ".join(platform_config.watch_directories)
                console.print(f"[dim]  Watching: {watch_dirs}[/dim]")
                console.print(f"[dim]  Debounce: {platform_config.debounce_seconds}s[/dim]")

                if platform_config.auto_dbt:
                    console.print("[dim]  Auto-cascade: sync → dbt[/dim]")

                console.print()
            except RuntimeError as e:
                # File watcher is non-critical - platform still works without it
                console.print(f"[yellow]⚠[/yellow]  File watcher failed to start: {escape(str(e))}")
                from dango.exceptions import is_debug_mode

                if is_debug_mode():
                    import traceback

                    console.print(traceback.format_exc())
                console.print("[dim]Platform will work, but auto-sync is disabled.[/dim]")
                console.print("[dim]You can manually run 'dango sync' when files change.[/dim]")
                console.print()
        else:
            console.print("[dim]File watcher disabled (auto_sync=false)[/dim]")
            console.print()

        # Print success summary
        if metabase_configured:
            console.print("[green]🎉 Dango is running![/green]")
        else:
            console.print("[yellow]⚠ Dango is running (with issues)[/yellow]")
        console.print()
        console.print("[bold cyan]Access your platform:[/bold cyan]")
        console.print()
        console.print(f"  Dashboard:  [link={base_url}]{base_url}[/link]")
        if metabase_configured:
            console.print(f"  Metabase:   [link={base_url}/metabase]{base_url}/metabase[/link]")
        else:
            console.print(
                f"  Metabase:   [dim strikethrough]{base_url}/metabase[/dim strikethrough] [red](not configured)[/red]"
            )
        console.print(f"  dbt Docs:   [link={base_url}/dbt-docs]{base_url}/dbt-docs[/link]")
        console.print(f"  API:        [link={base_url}/api]{base_url}/api[/link]")
        console.print()
        console.print("[dim]💡 Change port in .dango/project.yml under platform.port[/dim]")
        console.print()

        # Password reminder — help users who forgot their admin credentials
        try:
            from dango.auth.admin import get_auth_db_path

            db_path = get_auth_db_path(project_root)
            if db_path.exists():
                console.print(
                    "[dim]🔑 Forgot password? Run 'dango auth reset-password <email>'[/dim]"
                )
                console.print()
        except Exception:  # noqa: BLE001
            pass  # auth module may not be initialized yet

        console.print("[dim]Run 'dango stop' to shut down services.[/dim]")

        # Open dashboard in browser after health check
        import time
        import webbrowser

        import requests

        console.print()
        console.print("[dim]Waiting for services to be ready...[/dim]")

        # Wait for both FastAPI and Metabase to be ready
        from dango.utils.process import is_process_running

        max_wait = 180
        fastapi_ready = False
        metabase_ready = False
        process_died = False

        for _i in range(max_wait):
            # Check if FastAPI process is still alive
            if fastapi_pid and not is_process_running(fastapi_pid):
                console.print("[red]⚠[/red]  Web UI process exited unexpectedly")
                process_died = True
                break

            try:
                if not fastapi_ready:
                    response = requests.get(f"{base_url}/api/health", timeout=1)
                    if response.status_code == 200:
                        fastapi_ready = True
                        console.print("[dim]  ✓ Web UI ready[/dim]")
            except Exception:  # noqa: BLE001
                pass

            try:
                if not metabase_ready:
                    metabase_response = requests.get(
                        f"http://localhost:{platform_config.metabase_port}/api/health", timeout=1
                    )
                    if metabase_response.status_code == 200:
                        metabase_ready = True
                        console.print("[dim]  ✓ Metabase ready[/dim]")
            except Exception:  # noqa: BLE001
                pass

            if fastapi_ready and metabase_ready:
                break

            time.sleep(1)

        if not process_died:
            if not fastapi_ready:
                console.print(
                    "[yellow]⚠[/yellow]  Web UI not ready within timeout (may still be starting)"
                )
            if not metabase_ready:
                console.print(
                    "[yellow]⚠[/yellow]  Metabase not ready within timeout (may still be starting)"
                )

        try:
            webbrowser.open(base_url)
            console.print("[dim]✨ Opening Dango in your browser...[/dim]")
        except Exception:
            logger.debug("browser_open_failed", exc_info=True)

    except click.Abort:
        # User cancelled or intentional abort - re-raise without extra cleanup
        # (cleanup already handled where abort was raised)
        raise
    except DockerIdentityCollisionError as e:
        # Confirmed project-identity collision (BUGS-FOUND.md 2026-09-09) —
        # do NOT attempt the generic rollback below, which would call
        # stop_services() again for the same colliding compose project name.
        # The whole point of this guard is to refuse to touch that project's
        # containers at all until a human investigates.
        console.print()
        msg = format_structured_error(
            what_failed="Docker project-identity collision detected",
            causes=[str(e)],
            suggested_fix="Run 'dango docker-audit' to investigate before taking any manual Docker action.",
        )
        console.print(f"[red]Error:[/red]\n{msg}")
        console.print()
        raise click.Abort() from e
    except Exception as e:
        # Unexpected error - undo what this run started
        console.print()
        console.print(f"[red]❌ Unexpected error:[/red] {escape(str(e))}")
        console.print()
        roll_back_started(project_root, started)
        console.print()
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print("[dim]Stack trace:[/dim]")
            console.print(traceback.format_exc())
            console.print()
        raise click.Abort() from None


@click.command()
@click.option("--all", "stop_all", is_flag=True, help="Stop ALL Dango containers from any project")
@click.pass_context
def stop(ctx: click.Context, stop_all: bool) -> None:
    """
    Stop all Dango data platform services.

    Stops:
      - FastAPI backend (Web UI)
      - File watcher
      - Metabase (BI dashboards)
      - dbt-docs (documentation server)

    Use --all to stop containers from ALL projects (useful when switching between projects).
    """
    from pathlib import Path

    from dango.config import ConfigLoader
    from dango.exceptions import DockerIdentityCollisionError, format_structured_error
    from dango.platform import DockerManager, compose_exec
    from dango.platform.network import NetworkConfig

    from ..helpers.process_manager import stop_fastapi_server
    from ..utils import require_project_context

    console.print("🍡 [bold]Stopping Dango Platform...[/bold]")
    console.print()

    # Handle --all flag (doesn't require project context)
    if stop_all:
        # Create a dummy manager just to call the global cleanup method
        manager = DockerManager(Path.cwd())
        note = _docker_not_reachable_note(manager, compose_exec.uses_helper(), nothing_stopped=True)
        if note:
            console.print(note)
            console.print()
            return
        if not manager.stop_all_dango_containers(all_projects=True):
            raise click.Abort()
        console.print()
        console.print("[green]✅ Stopped all Dango containers[/green]")
        console.print()
        return

    try:
        project_root = require_project_context(ctx)

        # Load project config
        config_loader = ConfigLoader(project_root)
        config = config_loader.load_config()
        project_name = config.project.name

        console.print("[cyan]Stopping services...[/cyan]")

        # Stop file watcher
        from dango.platform.watcher_lifecycle import (
            get_watcher_status,
            kill_orphan_watchers,
            stop_file_watcher,
        )

        watcher_was_running = get_watcher_status(project_root)["running"]
        watcher_stopped = stop_file_watcher(project_root)
        if watcher_was_running and not watcher_stopped:
            console.print("[yellow]⚠[/yellow] Failed to stop file watcher")
        orphans_killed = kill_orphan_watchers(project_root)
        if orphans_killed:
            console.print(f"[yellow]⚠[/yellow] Killed {orphans_killed} orphaned watcher(s)")

        # Stop Marimo notebook server
        from dango.notebooks.manager import get_marimo_status, stop_idle_checker, stop_marimo

        stop_idle_checker()
        marimo_was_running = get_marimo_status(project_root)["running"]
        marimo_stopped = stop_marimo(project_root)
        if marimo_was_running and not marimo_stopped:
            console.print("[yellow]⚠[/yellow] Failed to stop Marimo")

        # Stop FastAPI backend
        stop_fastapi_server(project_root, verbose=False)

        # Stop Docker services
        manager = DockerManager(project_root)
        note = _docker_not_reachable_note(manager, compose_exec.uses_helper())
        if note:
            console.print(note)
        elif not manager.stop_services():
            console.print(
                "[yellow]Warning:[/yellow] Some Docker services may not have stopped cleanly"
            )
            raise click.Abort()

        # Update project status in routing registry
        net_config = NetworkConfig()
        project_info = net_config.get_project_info(project_name)
        if project_info:
            net_config.update_project_status(project_name, "stopped")
            console.print(f"[dim]✓ Marked {project_name} as stopped[/dim]")

        console.print()
        console.print("[green]✅ All services stopped[/green]")
        console.print()

    except DockerIdentityCollisionError as e:
        msg = format_structured_error(
            what_failed="Docker project-identity collision detected",
            causes=[str(e)],
            suggested_fix="Run 'dango docker-audit' to investigate before taking any manual Docker action.",
        )
        console.print(f"[red]Error:[/red]\n{msg}")
        raise click.Abort() from e
    except click.Abort:
        raise
    except Exception as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}")
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e


def _docker_not_reachable_note(
    manager: Any, helper: bool, nothing_stopped: bool = False
) -> str | None:
    """One dim line when Docker is missing or its daemon is down (nothing to stop), else None."""
    if helper:
        return None
    if not docker_binary_present():
        tail = "nothing was stopped" if nothing_stopped else "Docker services were not checked"
        return f"[dim]Docker is not available (no 'docker' command found), so {tail}.[/dim]"
    if not manager.is_docker_daemon_running():
        return "[dim]Docker is not running, so no Dango containers are running.[/dim]"
    return None


def _find_mcp_server_process(project_root: Path) -> int | None:
    """Scan running processes for a `dango mcp run` server matching this
    project, identified by its DANGO_PROJECT_ROOT environment variable (set
    by `dango mcp setup` since 1.0.8-OPS-4). Returns the PID if found, None
    otherwise.

    MCP processes are spawned entirely by the LLM client (Claude Code,
    Cursor, Windsurf), not by `dango start`, and are never written to any PID
    file Dango tracks — this is read-only detection, never process
    management. This function must never attempt to start, stop, or
    otherwise control what it finds.

    Mirrors `platform.local.watcher_lifecycle.kill_orphan_watchers()`'s scan
    shape (`psutil.process_iter` over all processes, filtered by cmdline
    substring, with the same NoSuchProcess/AccessDenied/ZombieProcess guard)
    rather than shelling out to `pgrep` or `ps`: no new external-tool
    dependency, and it's the existing tested pattern in this codebase for
    "scan all processes by cmdline content."
    """
    import psutil

    resolved_project_root = project_root.resolve()

    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = proc.info.get("cmdline") or []
            if not cmdline:
                continue

            # Identify candidate `dango mcp run` processes by argv shape: see
            # mcp_setup.py's _resolve_dango_cmd()/_setup_claude_code(), which
            # always spawns it as [<path>/dango, "mcp", "run"]. Live-verified
            # this does NOT mean argv[0] is the "dango" script: the console
            # script has a `#!/path/to/python` shebang, so the kernel
            # rewrites argv to [<python-interpreter>, <path>/dango, "mcp",
            # "run"] — the "dango" token can land at any early index, not
            # just 0. Check the whole cmdline for a "dango"/"dango.exe"
            # basename instead of assuming a fixed position.
            has_dango_exe = any(Path(arg).name in ("dango", "dango.exe") for arg in cmdline)
            has_mcp_run = "mcp" in cmdline and "run" in cmdline
            if not (has_dango_exe and has_mcp_run):
                continue

            env = proc.environ()
            env_root = env.get("DANGO_PROJECT_ROOT")
            if env_root and Path(env_root).resolve() == resolved_project_root:
                return int(proc.info["pid"])
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
        ):
            continue

    return None


@click.command()
@click.pass_context
def status(ctx: click.Context) -> None:
    """
    Show Dango platform status.

    Displays:
      - Project information
      - Service health (running/stopped)
      - Access URLs
      - Network routing (if using shared nginx)
    """
    from rich.table import Table

    from dango.config import ConfigLoader
    from dango.platform import DockerManager
    from dango.platform.network import NetworkConfig, NginxManager

    from ..helpers.process_manager import get_fastapi_status
    from ..utils import require_project_context

    console.print("🍡 [bold]Dango Platform Status[/bold]")
    console.print()

    try:
        project_root = require_project_context(ctx)

        # Load project config
        config_loader = ConfigLoader(project_root)
        config = config_loader.load_config()
        project_name = config.project.name

        # Initialize network managers
        net_config = NetworkConfig()
        nginx_manager = NginxManager(net_config)

        # Get project network info
        project_info = net_config.get_project_info(project_name)

        # Display project info
        if project_info:
            console.print(f"[bold]Project:[/bold] {project_name}")
            if hasattr(config.project, "organization"):
                console.print(f"[bold]Organization:[/bold] {config.project.organization}")
            console.print(f"[bold]Status:[/bold] {project_info['status'].capitalize()}")
            console.print(f"[bold]URL:[/bold] http://{project_info['domain']}")
            console.print()
        else:
            console.print(f"[bold]Project:[/bold] {project_name}")
            console.print("[bold]Status:[/bold] Not registered (running in localhost mode)")
            console.print()

        # Get FastAPI status
        fastapi_status = get_fastapi_status(project_root)

        # Get file watcher status
        from dango.platform.watcher_lifecycle import get_watcher_status

        watcher_status = get_watcher_status(project_root)

        # Get Docker services status
        manager = DockerManager(project_root)
        docker_statuses = manager.get_service_status()

        # Determine base URL
        if project_info:
            base_url = f"http://{project_info['domain']}"
        elif fastapi_status["running"]:
            # Use the port from running FastAPI
            base_url = fastapi_status["url"]
        else:
            base_url = "http://localhost:8800"

        # Create status table
        table = Table(title="Services", show_header=True, header_style="bold cyan")
        table.add_column("Service", style="bold")
        table.add_column("Status")

        # Add nginx status (if using domain mode)
        if nginx_manager.is_running():
            table.add_row("nginx (shared, port 80)", "[green]● Running[/green]")

        # Add DuckDB (always embedded)
        table.add_row("DuckDB (embedded)", "[green]● Running[/green]")

        # Add file watcher
        if watcher_status["running"]:
            table.add_row(
                "File Watcher (auto-sync)",
                f"[green]● Running[/green] (PID {watcher_status['pid']})",
            )
        else:
            # Check if auto-sync is enabled
            config = config_loader.load_config()
            if config.platform.auto_sync:
                table.add_row("File Watcher (auto-sync)", "[red]● Stopped[/red]")
            else:
                table.add_row("File Watcher (auto-sync)", "[dim]● Disabled[/dim]")

        # Add Web UI / FastAPI — BUG-243: cloud uses systemd, local uses PID file
        from dango.config.helpers import is_running_on_cloud

        cloud_mode = is_running_on_cloud()
        if cloud_mode:
            import subprocess

            try:
                systemd_result = subprocess.run(
                    ["systemctl", "is-active", "dango-web"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    encoding="utf-8",
                    errors="replace",
                )
                state = systemd_result.stdout.strip()
                if state == "active":
                    table.add_row("Web UI (systemd)", "[green]● Running[/green]")
                else:
                    table.add_row(
                        "Web UI (systemd)",
                        f"[red]● {state.capitalize() if state else 'Unknown'}[/red]",
                    )
            except Exception:
                logger.debug("systemd_status_check_failed", exc_info=True)
                table.add_row("Web UI (systemd)", "[yellow]● Unknown[/yellow]")
        elif fastapi_status["running"]:
            table.add_row(
                f"Web UI (port {fastapi_status['port']})",
                f"[green]● Running[/green] (PID {fastapi_status['pid']})",
            )
        else:
            table.add_row(f"Web UI (port {fastapi_status['port']})", "[red]● Stopped[/red]")

        # Add Metabase
        if docker_statuses and "metabase" in docker_statuses:
            svc_status = docker_statuses["metabase"]
            if svc_status.value == "running":
                status_text = "[green]● Running[/green]"
            else:
                status_text = (
                    f"[{svc_status.value}]● {svc_status.value.capitalize()}[/{svc_status.value}]"
                )
            table.add_row(f"Metabase (port {config.platform.metabase_port})", status_text)
        else:
            table.add_row(
                f"Metabase (port {config.platform.metabase_port})", "[red]● Stopped[/red]"
            )

        # Add MCP server — read-only detection, Dango does not manage this
        # process's lifecycle (see _find_mcp_server_process docstring).
        mcp_pid = _find_mcp_server_process(project_root)
        if mcp_pid is not None:
            table.add_row("MCP server", f"[green]● Running[/green] (PID {mcp_pid})")
        else:
            # Dim/neutral, not red/Stopped: an MCP server not running is the
            # normal state for a project nobody has an LLM client connected
            # to right now, not an actionable problem like the other rows.
            table.add_row("MCP server", "[dim]● Not running[/dim]")

        console.print(table)
        console.print()

        # OAuth token health (stored metadata only — no API calls for fast output)
        try:
            from dango.oauth.storage import OAuthStorage

            oauth_storage = OAuthStorage(project_root)
            oauth_creds = oauth_storage.list()

            if oauth_creds:
                oauth_table = Table(
                    title="OAuth Tokens", show_header=True, header_style="bold cyan"
                )
                oauth_table.add_column("Source", style="bold")
                oauth_table.add_column("Status")
                oauth_table.add_column("Account", style="dim")

                has_warning = False
                for cred in oauth_creds:
                    if cred.is_expired():
                        token_status = "[red]Expired[/red]"
                        has_warning = True
                    elif cred.is_expiring_soon():
                        days_left = cred.days_until_expiry()
                        token_status = f"[yellow]Expires in {days_left}d[/yellow]"
                        has_warning = True
                    else:
                        token_status = "[green]Active[/green]"
                    oauth_table.add_row(cred.source_type, token_status, cred.account_info)

                console.print(oauth_table)
                if has_warning:
                    console.print(
                        "  [yellow]Run 'dango oauth check' for live token validation[/yellow]"
                    )
                console.print()
        except Exception:
            logger.debug("oauth_token_display_failed", exc_info=True)

        from .source_duplicates import print_duplicate_warnings

        print_duplicate_warnings(project_root)

        # Ambiguous dates the last syncs found in file sources that declare no format
        try:
            from dango.ingestion.csv_date_notices import recent_date_warnings

            date_notices = recent_date_warnings(project_root)
            if date_notices:
                console.print("[bold yellow]Dates that can be read two ways[/bold yellow]")
                for notice_list in date_notices.values():
                    for notice in notice_list:
                        console.print(f"  [yellow]⚠[/yellow] {escape(notice)}")
                console.print()
        except Exception:
            logger.debug("date_notice_display_failed", exc_info=True)

        # Print quick start commands
        any_running = fastapi_status["running"] or bool(docker_statuses)
        if not any_running:
            console.print("[yellow]No services running[/yellow]")
            console.print()
            console.print("Start services with: [cyan]dango start[/cyan]")
        else:
            console.print("[green]✓ Platform is running[/green]")
            console.print()
            console.print("[bold]Access your platform:[/bold]")
            console.print(f"  Dashboard:  {base_url}")
            console.print(f"  Metabase:   {base_url}/metabase")
            console.print(f"  dbt Docs:   {base_url}/dbt-docs")
            console.print(f"  API:        {base_url}/api")
            console.print()

        # Show active routes if nginx is running
        if nginx_manager.is_running() and net_config.list_projects():
            console.print("[bold]Active Routes (shared nginx):[/bold]")
            for name, info in net_config.list_projects().items():
                if info["status"] == "running":
                    marker = " (this project)" if name == project_name else ""
                    console.print(
                        f"  [green]✓[/green] {info['domain']} → localhost:{info['backend_port']}{marker}"
                    )
                else:
                    console.print(
                        f"  [dim]○ {info['domain']} → localhost:{info['backend_port']} (stopped)[/dim]"
                    )
            console.print()

        if any_running:
            console.print("[dim]Run 'dango stop' to shut down services.[/dim]")

        # Show log file location if FastAPI was running
        if fastapi_status["log_file"].exists():
            console.print()
            console.print(f"[dim]Logs: {fastapi_status['log_file']}[/dim]")

        # Check for available updates (cached, non-blocking)
        try:
            from dango import __version__ as current_version
            from dango.cli.commands.upgrade import get_latest_version_cached

            latest_version = get_latest_version_cached(project_root)
            if latest_version:
                from packaging.version import Version

                if Version(latest_version) > Version(current_version):
                    console.print()
                    console.print(
                        f"[yellow]Update available:[/yellow] "
                        f"{current_version} → [bold]{latest_version}[/bold]  "
                        f"Run [cyan]dango upgrade[/cyan] to update."
                    )
        except Exception:  # noqa: BLE001
            logger.debug("version_check_failed", exc_info=True)

    except click.Abort:
        raise
    except Exception as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}")
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e
