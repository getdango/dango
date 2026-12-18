"""dango/cli/utils.py

CLI display helpers and project context utilities.
"""

import subprocess
import sys
from pathlib import Path
from typing import TextIO

import click
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from dango.config import ProjectNotFoundError
from dango.config.helpers import find_project_root

console = Console()


def check_v01x_project() -> None:
    """Check if current directory is a v0.1.x project and exit with migration guidance.

    Detection heuristics:
    1. ``dango.yml`` in cwd — legacy single-file config.
    2. ``.dango/project.yml`` exists but ``.dango/auth.db`` (created by v1's
       ``dango init``) is missing AND ``data/warehouse.duckdb`` exists (ruling
       out a freshly cloned v1 project that hasn't been initialised yet).
    """
    cwd = Path.cwd()
    is_v01x = (cwd / "dango.yml").exists() or (
        (cwd / ".dango" / "project.yml").exists()
        and not (cwd / ".dango" / "auth.db").exists()
        and (cwd / "data" / "warehouse.duckdb").exists()
    )
    if is_v01x:
        console.print(
            "[yellow]This project was created with Dango v0.1.x. "
            "v1.0 requires a new project.[/yellow]\n\n"
            "To get started with v1:\n"
            "  1. Back up your data\n"
            "  2. Create a new directory\n"
            "  3. Run: dango init\n\n"
            "See https://docs.getdango.dev for the migration guide."
        )
        raise click.Abort()


def stdin_is_interactive() -> bool:
    """True when a person can answer a prompt: stdin is open and is a terminal.

    Used for a destructive confirmation that has a ``--yes`` flag, where waiting on a pipe or a
    closed stream would hang a script. It is not a general "no prompts" check: ``click.prompt``
    reads piped answers and raises on EOF, and other prompts rely on that.
    """
    stream = sys.stdin
    try:
        if stream is None or stream.closed or not stream.isatty():
            return False
    except (ValueError, OSError, AttributeError):
        return False
    # Windows also calls the NUL device a terminal (``stdin=DEVNULL``, ``< NUL``)
    return sys.platform != "win32" or _is_windows_console(stream)


def _is_windows_console(stream: TextIO) -> bool:
    """Windows: False when the stream's handle is not a console (the NUL device, for one).

    A stream without a file descriptor (an IDE's input window) is taken at its ``isatty()``.
    """
    if sys.platform != "win32":
        return True
    import ctypes
    import msvcrt

    try:
        fd = stream.fileno()
    except (AttributeError, ValueError, OSError):
        return True
    try:
        handle = msvcrt.get_osfhandle(fd)
    except OSError:
        return False
    mode = ctypes.c_ulong()
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))


def require_project_context(ctx: click.Context) -> Path:
    """
    Ensure command is run in a Dango project.

    Args:
        ctx: Click context

    Returns:
        Project root path

    Raises:
        click.ClickException: If not in a project
    """
    try:
        return find_project_root()
    except ProjectNotFoundError as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}")
        raise click.Abort() from e


def require_push_platform() -> None:
    """Exit with a plain message, before any resource is made, where deploy and push cannot run."""
    from dango.exceptions import CloudProvisioningError
    from dango.platform.cloud.rsync_transport import require_push_supported

    try:
        require_push_supported()
    except CloudProvisioningError as exc:
        raise click.ClickException(str(exc)) from exc


def print_error(message: str) -> None:
    """Print error message."""
    console.print(f"[red]Error:[/red] {message}")


def print_success(message: str) -> None:
    """Print success message."""
    console.print(f"[green]✓[/green] {message}")


def print_info(message: str) -> None:
    """Print info message."""
    console.print(f"[blue]ℹ[/blue] {message}")


def print_warning(message: str) -> None:
    """Print warning message."""
    console.print(f"[yellow]⚠[/yellow] {message}")


def print_panel(content: str, title: str, border_style: str = "blue") -> None:
    """Print content in a panel."""
    console.print(Panel(content, title=title, border_style=border_style))


def safe_confirm(
    text: str,
    default: bool = False,
    *,
    abort: bool = False,
) -> bool:
    """Prompt with ``(yes/no)`` format instead of click.confirm's ``[y/N]``.

    Uses ``click.prompt`` under the hood so the prompt is explicit and
    unambiguous in non-interactive / CI environments.

    The prompt is always shown. When no input can be read (stdin closed or at end of
    file, as in CI) the *default* value is returned, so a non-interactive run never hangs.

    Args:
        text: The confirmation question to display.
        default: Value returned when user presses Enter (or stdin is not a TTY).
        abort: If *True* and the user answers "no", raise ``click.Abort``.

    Returns:
        ``True`` if the user answered yes, ``False`` otherwise.

    Raises:
        click.Abort: When *abort* is ``True`` and the answer is no.
    """
    default_str = "yes" if default else "no"
    while True:
        try:
            result = click.prompt(f"{text} (yes/no)", default=default_str, show_default=True)
        except (click.Abort, EOFError):
            # Non-interactive context with no input available
            if not default and abort:
                raise click.Abort() from None
            return default
        normalised = str(result).lower().strip()
        if normalised not in ("yes", "y", "no", "n"):
            click.echo("Please answer yes or no.")
            continue
        answered_yes = normalised in ("yes", "y")

        if not answered_yes and abort:
            raise click.Abort()

        return answered_yes


def confirm(message: str, default: bool = False) -> bool:
    """Ask for confirmation.

    Delegates to :func:`safe_confirm` which uses the explicit ``(yes/no)``
    prompt format.

    Args:
        message: Confirmation message
        default: Default value if user just presses Enter

    Returns:
        True if confirmed, False otherwise
    """
    return safe_confirm(message, default=default)


def get_git_branch(project_root: Path | None = None) -> str | None:
    """
    Get current git branch name.

    Args:
        project_root: Project root directory (defaults to current directory)

    Returns:
        Branch name if in git repo, None otherwise
    """
    try:
        cwd = str(project_root) if project_root else None
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=2,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:  # noqa: BLE001
        pass

    return None


def load_cloud_config_with_ssh(ctx: click.Context) -> tuple:
    """Load CloudConfig and return a connected SSHManager.

    Returns:
        Tuple of (CloudConfig, connected SSHManager).  Caller must close SSH.

    Raises:
        SystemExit: If no deployment is configured or SSH connection fails.
    """
    from dango.config.loader import ConfigLoader
    from dango.platform.cloud.ssh import SSHManager

    project_root: Path = require_project_context(ctx)
    loader = ConfigLoader(project_root)
    cloud_cfg = loader.load_cloud_config()

    if cloud_cfg is None or cloud_cfg.droplet_ip is None:
        console.print(
            "[red]Error:[/red] No cloud deployment found. "
            "Run [bold]dango deploy[/bold] to provision a server first."
        )
        raise SystemExit(1)

    key_path = project_root / cloud_cfg.ssh_key_path
    ssh = SSHManager(key_path=key_path)

    try:
        ssh.connect(cloud_cfg.droplet_ip, username="root")
    except Exception as exc:
        console.print(f"[red]Error:[/red] SSH connection failed: {escape(str(exc))}")
        raise SystemExit(1) from exc

    return cloud_cfg, ssh


def check_git_branch_warning(project_root: Path | None = None) -> None:
    """
    Check if on main/master branch and show gentle warning.

    This is a friendly reminder to work on feature branches,
    not a hard blocker. Users can proceed if they choose.

    Args:
        project_root: Project root directory (defaults to current directory)
    """
    branch = get_git_branch(project_root)

    if branch in ["main", "master"]:
        console.print()
        console.print(
            Panel(
                f"[yellow]⚠️  You're on the [bold]{branch}[/bold] branch.[/yellow]\n\n"
                "💡 Consider creating a feature branch for data changes:\n"
                "   [dim]git checkout -b data/update-sources[/dim]\n\n"
                "This makes it easier to review and rollback changes if needed.",
                title="Git Branch Reminder",
                border_style="yellow",
            )
        )
        console.print()


def current_compose_project() -> str | None:
    """Compose project name of the project the CLI runs in, or ``None`` outside a project."""
    try:
        from dango.platform.docker import get_compose_project_name

        return get_compose_project_name(find_project_root())
    except Exception:
        return None


def class_for_missing_dir(project_id: str | None, volumes: list[str]) -> str:
    """Classification of a docker group whose working directory is gone.

    A group that owns a ``*_metabase-data`` volume (labelled with a project id, unlabelled or
    with labels that could not be read) may be a project that moved, so it is never safe to
    clean; only a group with no such volume is "orphaned".
    """
    holds_data = project_id is not None or any(v.endswith("_metabase-data") for v in volumes)
    return "needs_attention" if holds_data else "orphaned"
