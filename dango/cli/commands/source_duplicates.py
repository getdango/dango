"""dango/cli/commands/source_duplicates.py

`dango source clear-duplicate-warning <source>`: removes the saved warning that some rows of a
source may be in the warehouse twice. It changes no data. Registered on the `source` group in
`cli/main.py`. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from pathlib import Path

import click
from rich.markup import escape

from dango.cli import console


@click.command("clear-duplicate-warning")
@click.argument("source_name")
@click.pass_context
def clear_duplicate_warning(ctx: click.Context, source_name: str) -> None:
    """
    Remove the warning that rows of SOURCE_NAME may be in the warehouse twice.

    Run it after you have checked the tables the warning names (the warning
    shows a read-only query that lists rows stored more than once). It changes
    no data. A successful 'dango sync SOURCE_NAME --full-refresh' also clears
    the tables it reloads.

    Example:
      dango source clear-duplicate-warning stripe
    """
    from dango.utils.possible_duplicates import clear_warning, qualified_tables, read_warning

    from ..utils import require_project_context

    project_root = require_project_context(ctx)
    try:
        warning = read_warning(project_root, source_name)
        cleared = clear_warning(project_root, source_name)
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {escape(str(exc))}")
        raise click.Abort() from exc
    except OSError as exc:
        console.print(
            f"[red]Error:[/red] could not remove the warning ({type(exc).__name__}). "
            "Check that the project's .dango/state folder can be written."
        )
        raise click.Abort() from exc
    if not cleared or warning is None:
        console.print(f"No possible-duplicates warning is saved for '{escape(source_name)}'.")
        return
    tables = ", ".join(qualified_tables(warning)) or "tables not known"
    console.print(
        f"[green]Cleared the possible-duplicates warning for '{escape(source_name)}'[/green] "
        f"({escape(tables)}). No data was changed."
    )


def print_duplicate_warnings(project_root: Path) -> None:
    """Print every saved possible-duplicates warning of the project (used by `dango status`)."""
    from dango.utils.possible_duplicates import list_warnings, warning_text

    for warning in list_warnings(project_root):
        console.print(
            f"[yellow]{escape(warning_text(warning))}[/yellow]", soft_wrap=True, highlight=False
        )
        console.print()
