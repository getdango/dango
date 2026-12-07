"""dango/cli/main.py

CLI entry point for the Dango data platform.

Registers all command modules from dango.cli.commands and provides the
top-level ``cli`` group with version info and project-root discovery.
"""

from typing import Any

import click
from rich.markup import escape

from dango import __version__
from dango.cli.commands.analyze import analyze, monitor
from dango.cli.commands.auth import auth
from dango.cli.commands.cleanup import cleanup
from dango.cli.commands.config_cmd import config
from dango.cli.commands.dashboard import dashboard
from dango.cli.commands.data import db, validate
from dango.cli.commands.deploy import deploy
from dango.cli.commands.dev import dev
from dango.cli.commands.docker_audit import docker_audit
from dango.cli.commands.doctor import doctor
from dango.cli.commands.governance import governance
from dango.cli.commands.local_backup import backup_group as local_backup_group
from dango.cli.commands.mcp_server import mcp_group
from dango.cli.commands.metabase_cmd import metabase
from dango.cli.commands.migrate import migrate
from dango.cli.commands.model import model
from dango.cli.commands.notebook import notebook
from dango.cli.commands.oauth import oauth
from dango.cli.commands.platform import start, status, stop
from dango.cli.commands.project import info, init, rename
from dango.cli.commands.remote import remote
from dango.cli.commands.schedule import schedule
from dango.cli.commands.seed import seed
from dango.cli.commands.serve import serve
from dango.cli.commands.snapshot import snapshot
from dango.cli.commands.source import source, sync
from dango.cli.commands.source_duplicates import clear_duplicate_warning
from dango.cli.commands.telemetry import telemetry
from dango.cli.commands.transform import docs, generate, run
from dango.cli.commands.upgrade import upgrade
from dango.cli.commands.web import web
from dango.utils.stdio import ensure_safe_stdio


class _StdioSafeGroup(click.Group):
    """Top-level group that makes stdout/stderr safe before any output (incl. --help)."""

    def main(self, *args: Any, **kwargs: Any) -> Any:
        """Run the CLI after making stdout/stderr safe for non-encodable text."""
        ensure_safe_stdio()
        return super().main(*args, **kwargs)

    def invoke(self, ctx: click.Context) -> Any:
        """Run the command; a DuckDB lock conflict nobody handled becomes a plain message (exit 1)."""
        try:
            return super().invoke(ctx)
        except Exception as exc:
            from dango.exceptions import is_debug_mode
            from dango.utils.duckdb_lock_text import describe_error, is_duckdb_lock_error

            if (
                isinstance(exc, (click.ClickException, click.Abort, click.exceptions.Exit))
                or is_debug_mode()
                or not is_duckdb_lock_error(exc, follow_context=False)
            ):
                raise
            from dango.cli import console

            project_root = (ctx.obj or {}).get("project_root")
            console.print(f"[red]Error:[/red] {escape(describe_error(exc, project_root))}")
            ctx.exit(1)


@click.group(cls=_StdioSafeGroup)
@click.version_option(version=__version__, prog_name="dango")
@click.pass_context
def cli(ctx: click.Context) -> None:
    """
    🍡 Dango - Open source data platform

    Professional analytics stack built with production-grade tools.

    Common commands:
      dango init       Create a new data project
      dango start      Start data platform services
      dango sync       Load data from all sources
      dango status     Show platform status

    For help on a specific command:
      dango <command> --help
    """
    ctx.ensure_object(dict)

    import os
    import sys

    # Find the project root first: it decides where the log file goes. A command run from a
    # project subdirectory logs in the project, and one run outside any project (init, --help
    # of a subcommand) creates no .dango directory in the working directory.
    try:
        from dango.config.helpers import find_project_root

        ctx.obj["project_root"] = find_project_root()
    except Exception:
        # Not in a project - that's OK for some commands like init
        ctx.obj["project_root"] = None

    from dango.logging import configure_logging

    if os.environ.get("DANGO_PROJECT_ROOT"):
        configure_logging()  # a server process names its project explicitly
    elif ctx.obj["project_root"] is not None:
        configure_logging(log_dir=ctx.obj["project_root"] / ".dango" / "logs")
    else:
        configure_logging(file_logging=False)

    # Warn if the dango binary doesn't match the active venv
    venv_prefix = os.environ.get("VIRTUAL_ENV")
    if venv_prefix and not sys.executable.startswith(venv_prefix):
        click.echo(
            "Warning: Running 'dango' from outside the active venv. "
            "Run 'hash -r' or restart your terminal.",
            err=True,
        )


# --- Register top-level commands ---
cli.add_command(analyze)
cli.add_command(init)
cli.add_command(rename)
cli.add_command(info)
cli.add_command(start)
cli.add_command(stop)
cli.add_command(status)
cli.add_command(sync)
cli.add_command(run)
cli.add_command(docs)
cli.add_command(generate)
cli.add_command(validate)
cli.add_command(web)
cli.add_command(serve)
cli.add_command(upgrade)
cli.add_command(cleanup)
cli.add_command(doctor)
cli.add_command(docker_audit)

# --- Register command groups ---
source.add_command(clear_duplicate_warning)
cli.add_command(source)
cli.add_command(config)
cli.add_command(db)
cli.add_command(auth)
cli.add_command(oauth)
cli.add_command(model)
cli.add_command(seed)
cli.add_command(dashboard)
cli.add_command(metabase)
cli.add_command(mcp_group)
cli.add_command(migrate)
cli.add_command(remote)
cli.add_command(notebook)
cli.add_command(schedule)
cli.add_command(deploy)
cli.add_command(dev)
cli.add_command(governance)
cli.add_command(monitor)
cli.add_command(snapshot)
cli.add_command(local_backup_group)
cli.add_command(telemetry)


def main() -> None:
    """Entry point for CLI."""
    cli(obj={})


if __name__ == "__main__":
    main()
