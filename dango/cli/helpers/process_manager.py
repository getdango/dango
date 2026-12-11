"""dango/cli/helpers/process_manager.py

FastAPI server process management and PID file helpers.
"""

import contextlib
import subprocess
import time
from pathlib import Path

import psutil
from rich.console import Console
from rich.markup import escape

from dango.utils import process_group
from dango.utils.process import (
    PidRecord,
    is_process_running,
    kill_process,
    read_pid_record,
    write_pid_record,
)
from dango.utils.stdio import utf8_stdio_env

from .port_manager import check_port_in_use, get_process_using_port

console = Console()


def get_pid_file_path(project_root: Path) -> Path:
    """Get path to PID file for FastAPI server."""
    return project_root / ".dango" / "web.pid"


def write_pid_file(project_root: Path, pid: int) -> None:
    """
    Write PID to file, alongside the process's start time for identity verification.

    See dango.utils.process.write_pid_record — storing the start time lets a later
    reader detect PID reuse (1.0.8-OPS-1) instead of trusting the bare PID number.

    Args:
        project_root: Project root directory
        pid: Process ID to write
    """
    write_pid_record(get_pid_file_path(project_root), pid)


def read_pid_record_for_project(project_root: Path) -> PidRecord | None:
    """
    Read the PID record (PID + start time) for the FastAPI server.

    Old-format bare-integer PID files (pre-1.0.8-OPS-1) are returned with
    start_time=None — "identity unknown," not an error. Callers should pass the
    start_time through to is_process_running()/kill_process() so identity gets
    verified whenever it's known, and falls back to existence-only checking when
    it isn't.

    Args:
        project_root: Project root directory

    Returns:
        PidRecord if file exists and is parseable, None otherwise
    """
    return read_pid_record(get_pid_file_path(project_root))


def is_project_server_running(project_root: Path) -> bool:
    """True only if THIS project's web server (per .dango/web.pid) is alive.

    Never infer from "the configured port is in use" — another Dango project
    may be listening on the default port.
    """
    try:
        record = read_pid_record_for_project(project_root)
    except Exception:  # noqa: BLE001
        return False
    if record is None:
        return False
    return is_process_running(record.pid, expected_start_time=record.start_time)


def read_pid_file(project_root: Path) -> int | None:
    """
    Read PID from file.

    Backward-compatible: returns just the PID, dropping identity info. Callers that
    intend to signal the process (kill it) should use read_pid_record_for_project()
    instead so identity gets verified before the PID is trusted.

    Args:
        project_root: Project root directory

    Returns:
        PID if file exists and valid, None otherwise
    """
    record = read_pid_record_for_project(project_root)
    return record.pid if record else None


def remove_pid_file(project_root: Path) -> None:
    """
    Remove PID file.

    Args:
        project_root: Project root directory
    """
    pid_file = get_pid_file_path(project_root)
    try:
        if pid_file.exists():
            pid_file.unlink()
    except OSError:  # noqa: BLE001
        pass


class ServerAlreadyRunningError(RuntimeError):
    """``web.pid`` names a live server, so ``start_fastapi_server`` started nothing."""

    def __init__(self, pid: int) -> None:
        super().__init__(
            f"FastAPI server is already running (PID {pid}).\n"
            "Stop it with 'dango stop' or check status with 'dango status'"
        )
        self.pid = pid


def start_fastapi_server(project_root: Path, host: str = "0.0.0.0", port: int = 8080) -> int | None:
    """
    Start FastAPI server in background.

    Args:
        project_root: Project root directory
        host: Host to bind to
        port: Port to bind to

    Returns:
        PID of started process, or None if failed

    Raises:
        ServerAlreadyRunningError: ``web.pid`` names a live server
        RuntimeError: If port is already in use or server fails to start
    """
    import sys

    # Check if we already have a PID file first (more informative error)
    existing_record = read_pid_record_for_project(project_root)
    if existing_record and is_process_running(
        existing_record.pid, expected_start_time=existing_record.start_time
    ):
        raise ServerAlreadyRunningError(existing_record.pid)

    # Clean up stale PID file if exists
    if existing_record:
        remove_pid_file(project_root)

    # Check if port is already in use (by something else)
    if check_port_in_use(port):
        existing_pid_on_port = get_process_using_port(port)
        if existing_pid_on_port:
            raise RuntimeError(
                f"Port {port} is already in use by another process (PID {existing_pid_on_port}).\n"
                f"Kill it with: kill {existing_pid_on_port}\n"
                f"Or use a different port with: dango web --port <other_port>"
            )
        else:
            raise RuntimeError(
                f"Port {port} is already in use.\n"
                f"Find and stop the process using it, or use a different port."
            )

    # Start server as subprocess

    # Log file for server output
    log_file = project_root / ".dango" / "web.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)

    try:
        # Open log file
        log_handle = open(log_file, "w", encoding="utf-8", newline="\n")  # noqa: SIM115

        # Pass project root via env var so the uvicorn worker can resolve it
        import os

        env = {**os.environ, "DANGO_PROJECT_ROOT": str(project_root)}

        # Start uvicorn through dango.web.uvicorn_masked: the server's output is web.log, so the
        # project's secrets are masked in it as it is written
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "dango.web.uvicorn_masked",
                "dango.web.app:app",
                "--host",
                host,
                "--port",
                str(port),
                "--log-level",
                "info",
            ],
            cwd=project_root,
            env=utf8_stdio_env(env),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            **process_group.detach_kwargs(),  # Detach from parent session
        )

        # Record the PID at once, so that an interrupt during the wait below does not leave
        # a server `dango stop` cannot find. Best effort: it is written again afterwards.
        with contextlib.suppress(Exception):
            write_pid_file(project_root, proc.pid)

        # Give server a moment to start
        time.sleep(2)

        # Check if process is still running
        if proc.poll() is not None:
            # Process exited immediately, something went wrong. Remove only our own record.
            record = read_pid_record_for_project(project_root)
            if record is not None and record.pid == proc.pid:
                remove_pid_file(project_root)
            log_handle.close()
            raise RuntimeError(f"FastAPI server failed to start. Check logs at {log_file}")

        # Write PID file
        write_pid_file(project_root, proc.pid)

        # Don't close log_handle - let subprocess write to it

        return proc.pid

    except Exception as e:
        if "log_handle" in locals():
            log_handle.close()
        raise RuntimeError(f"Failed to start FastAPI server: {e}") from e


def stop_fastapi_server(project_root: Path, verbose: bool = True) -> bool:
    """
    Stop FastAPI server.

    Args:
        project_root: Project root directory
        verbose: Print status messages

    Returns:
        True if server was stopped, False if it wasn't running
    """
    from dango.config import ConfigLoader

    # Try to stop using PID file first
    pid_record = read_pid_record_for_project(project_root)
    pid = pid_record.pid if pid_record else None

    if pid_record is not None:
        if not is_process_running(pid_record.pid, expected_start_time=pid_record.start_time):
            if verbose:
                console.print(
                    f"[yellow]⚠[/yellow] FastAPI server PID {pid} is not running (stale PID file)"
                )
            remove_pid_file(project_root)
        else:
            if verbose:
                console.print(f"Stopping FastAPI server (PID {pid})...")

            # Try to kill the process — identity-verified, so a stale PID file
            # pointing at a reused PID is never signaled (see 1.0.8-OPS-1).
            success = kill_process(
                pid_record.pid, timeout=10, expected_start_time=pid_record.start_time
            )

            # Clean up PID file
            remove_pid_file(project_root)

            if success:
                if verbose:
                    console.print("[green]✓[/green] FastAPI server stopped")
                return True
            else:
                if verbose:
                    console.print(f"[yellow]⚠[/yellow] Failed to stop process {pid}")
                # Continue to try port-based cleanup below

    # If PID file is missing or process couldn't be killed, try to find by port
    try:
        # Load config to get the port
        config_loader = ConfigLoader(project_root)
        config = config_loader.load_config()
        port = config.platform.port

        # Find processes using this port
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            errors="replace",
        )

        if result.returncode == 0 and result.stdout.strip():
            pids = result.stdout.strip().split("\n")

            # Check each process to see if it's a Dango process
            dango_pids = []
            other_pids = []
            resolved_project_root = project_root.resolve()

            for proc_pid_str in pids:
                try:
                    proc_pid = int(proc_pid_str.strip())

                    # Get process command line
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
                            # Verify CWD matches current project root to avoid
                            # killing servers from other Dango projects on the same port.
                            try:
                                proc = psutil.Process(proc_pid)
                                proc_cwd = Path(proc.cwd()).resolve()
                                if proc_cwd == resolved_project_root:
                                    dango_pids.append(proc_pid)
                                else:
                                    other_pids.append((proc_pid, cmd_line))
                                    if verbose:
                                        console.print(
                                            f"  [dim]Skipping Dango process {proc_pid} "
                                            f"(belongs to different project: {proc_cwd})[/dim]"
                                        )
                            except (
                                psutil.AccessDenied,
                                psutil.NoSuchProcess,
                                psutil.ZombieProcess,
                                OSError,
                            ) as e:
                                # Can't verify CWD → don't kill (conservative)
                                other_pids.append((proc_pid, cmd_line))
                                if verbose:
                                    console.print(
                                        f"  [yellow]⚠[/yellow] Could not verify CWD for "
                                        f"PID {proc_pid}: {escape(str(e))}"
                                    )
                        else:
                            other_pids.append((proc_pid, cmd_line))
                except (ValueError, Exception):
                    continue

            # Only auto-kill Dango processes
            if dango_pids:
                if verbose:
                    if pid is None:
                        console.print(
                            f"[blue]ℹ[/blue] Found Dango process(es) using port {port} (no PID file)"
                        )
                    console.print(f"Stopping Dango process(es) on port {port}...")

                killed_any = False
                for proc_pid in dango_pids:
                    if kill_process(proc_pid, timeout=5):
                        killed_any = True
                        if verbose:
                            console.print(f"  ✓ Killed Dango process {proc_pid}")

                if killed_any:
                    if verbose:
                        console.print("[green]✓[/green] FastAPI server stopped")
                    return True

            # Warn about non-Dango processes
            if other_pids:
                if verbose:
                    console.print(
                        f"[yellow]⚠[/yellow] Port {port} is in use by non-Dango process(es):"
                    )
                    for proc_pid, cmd_line in other_pids:
                        # Truncate long command lines
                        display_cmd = cmd_line if len(cmd_line) <= 60 else cmd_line[:57] + "..."
                        console.print(f"  PID {proc_pid}: {display_cmd}")
                    console.print()
                    console.print("[yellow]Refusing to kill non-Dango processes.[/yellow]")
                    console.print(
                        "[dim]Please manually stop these processes or change Dango's port.[/dim]"
                    )
                return False

            # No processes found (might have exited between lsof and ps)
            if not dango_pids and not other_pids:
                if verbose and pid is None:
                    console.print("[blue]ℹ[/blue] No FastAPI server PID file found")
                return False
        else:
            if verbose and pid is None:
                console.print("[blue]ℹ[/blue] No FastAPI server PID file found")
            return False

    except Exception as e:
        if verbose:
            console.print(f"[yellow]Warning:[/yellow] Could not check port: {escape(str(e))}")
        return False

    return False


def get_fastapi_status(project_root: Path) -> dict:
    """
    Get FastAPI server status.

    Args:
        project_root: Project root directory

    Returns:
        Dict with status info:
            - running: bool
            - pid: Optional[int]
            - port: int
            - url: Optional[str]
            - log_file: Path
    """
    pid_record = read_pid_record_for_project(project_root)
    log_file = project_root / ".dango" / "web.log"

    # Read port from project config (default 8800)
    port = 8800
    try:
        from dango.config import ConfigLoader

        config = ConfigLoader(project_root).load_config()
        port = config.platform.port
    except Exception:  # noqa: BLE001
        pass

    status: dict = {"running": False, "pid": None, "port": port, "url": None, "log_file": log_file}

    if pid_record and is_process_running(pid_record.pid, expected_start_time=pid_record.start_time):
        status["running"] = True
        status["pid"] = pid_record.pid
        status["url"] = f"http://localhost:{port}"

    return status
