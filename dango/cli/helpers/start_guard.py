"""dango/cli/helpers/start_guard.py

What `dango start` says, and what it undoes, when it cannot go on.

The rule: a failed start only stops what that same start started. A web server, file
watcher or containers that were already there are left alone. Runs on Windows, macOS
and Linux.
"""

import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

import click
from rich.markup import escape

from dango.cli import console
from dango.logging import get_logger

logger = get_logger(__name__)


@dataclass
class StartedServices:
    """What the current `dango start` has started so far."""

    containers: bool = False
    web: bool = False
    watcher: bool = False


def print_server_already_running(pid: int) -> None:
    """Say that this project's web server is running and was left running."""
    console.print(f"[red]Error:[/red] This project's web server is already running (PID {pid}).")
    console.print(
        "Nothing was stopped. To restart it, run [cyan]dango stop[/cyan], "
        "then [cyan]dango start[/cyan]."
    )


def abort_if_server_running(project_root: Path) -> None:
    """Abort when ``web.pid`` names a live process, before any container is touched.

    Same condition as the guard in ``start_fastapi_server``, which would refuse to start
    anyway, but only after the containers have been restarted.
    """
    from dango.cli.helpers.process_manager import read_pid_record_for_project
    from dango.utils.process import is_process_running

    record = read_pid_record_for_project(project_root)
    if record is None or not is_process_running(record.pid, expected_start_time=record.start_time):
        return
    if record.start_time is None:
        # Old-format PID file: the number may now belong to an unrelated program.
        console.print(
            f"[red]Error:[/red] .dango/web.pid names process {record.pid}, which is running, "
            "but Dango cannot tell whether it is this project's web server."
        )
        console.print(
            "Nothing was stopped. If it is not, delete .dango/web.pid and run "
            "[cyan]dango start[/cyan] again."
        )
    else:
        print_server_already_running(record.pid)
    console.print()
    raise click.Abort()


def abort_if_warehouse_locked(exc: Exception, project_root: Path) -> None:
    """Abort with a plain message when *exc* is DuckDB's lock conflict; else return."""
    from dango.utils.duckdb_lock_text import describe_error, is_duckdb_lock_error

    if not is_duckdb_lock_error(exc):
        return
    console.print(f"[red]Error:[/red] {escape(describe_error(exc, project_root))}")
    console.print("Nothing was stopped.")
    console.print()
    raise click.Abort() from exc


def roll_back_started(project_root: Path, started: StartedServices) -> None:
    """Stop what this run started, and nothing else. Best effort: never raises."""
    if not (started.containers or started.web or started.watcher):
        console.print("This command had not started any service, so there is nothing to roll back.")
        return

    console.print("[yellow]Rolling back: Stopping the services this command started...[/yellow]")
    try:
        if started.web:
            from dango.cli.helpers.process_manager import stop_fastapi_server

            stop_fastapi_server(project_root, verbose=False)
        if started.watcher:
            from dango.platform.watcher_lifecycle import stop_file_watcher

            stop_file_watcher(project_root)
        if started.containers:
            from dango.platform import DockerManager

            DockerManager(project_root).stop_services()
    except Exception:
        logger.debug("rollback_cleanup_failed", exc_info=True)

    console.print()
    console.print("[bold]The services this command started have been stopped.[/bold]")


_NOT_DOCKER = (
    "If the program is Docker (com.docker.backend, wslrelay or vpnkit), do not stop it: "
    "run dango stop in the other Dango project, or stop that container, instead."
)


def port_cleanup_lines(ports: list[int]) -> list[str]:
    """Advice for freeing *ports* by hand, using commands this computer has."""
    if sys.platform == "win32":
        return [
            *(f'netstat -ano | findstr /C:":{port} "' for port in ports),
            'tasklist /FI "PID eq <PID>"   (<PID> is the last column above; shows the program)',
            "taskkill /PID <PID> /F",
            _NOT_DOCKER,
        ]
    if shutil.which("lsof"):
        return [*(f"lsof -ti :{port} | xargs kill -9" for port in ports), _NOT_DOCKER]
    if shutil.which("ss"):
        return [
            *(f"ss -ltnp 'sport = :{port}'" for port in ports),
            "kill <PID>   (<PID> is the pid= value above)",
            _NOT_DOCKER,
        ]
    return [f"Close the program using port {port}" for port in ports]
