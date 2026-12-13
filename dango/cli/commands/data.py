"""dango/cli/commands/data.py

Database management commands (db status, db clean) and project validation.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import click
from rich.markup import escape

from dango.cli import console
from dango.utils.error_text import rich_error_text

if TYPE_CHECKING:
    from dango.config import DangoConfig


@click.group()
@click.pass_context
def db(ctx: click.Context) -> None:
    """
    Manage DuckDB database.

    Commands:
      dango db status     Show database status and orphaned tables
      dango db clean      Remove orphaned tables
    """
    pass


@db.command("status")
@click.pass_context
def db_status(ctx: click.Context) -> None:
    """
    Show database status including orphaned tables.

    Orphaned tables are tables that exist in DuckDB but have no corresponding
    source configuration in .dango/sources.yml
    """
    import duckdb
    from rich.table import Table

    from dango.config import get_config

    from ..utils import require_project_context

    console.print("🍡 [bold]Database Status[/bold]\n")

    try:
        project_root = require_project_context(ctx)
        config = get_config(project_root)
        duckdb_path = project_root / "data" / "warehouse.duckdb"

        if not duckdb_path.exists():
            console.print("[yellow]⚠️  No database found[/yellow]")
            console.print("Run 'dango sync' to create the database")
            return

        # Connect to database
        conn = duckdb.connect(str(duckdb_path), config={"access_mode": "read_only"})
        try:
            # Get all tables from relevant schemas (without row counts first)
            # Include: raw, raw_*, staging, intermediate, marts
            tables = conn.execute("""
                SELECT table_schema, table_name
                FROM information_schema.tables
                WHERE table_schema IN ('raw', 'staging', 'intermediate', 'marts')
                   OR table_schema LIKE 'raw_%'
                ORDER BY table_schema, table_name
            """).fetchall()

            # Get row counts for each table individually
            result = []
            for schema, table in tables:
                try:
                    row = conn.execute(f'SELECT COUNT(*) FROM "{schema}"."{table}"').fetchone()
                    count = row[0] if row else 0
                    result.append((schema, table, f"{count:,} rows"))
                except Exception:
                    result.append((schema, table, "Error"))
        finally:
            conn.close()

        # Build schema-to-table mapping from source configurations
        from ..db_helpers import build_schema_table_mapping, is_table_configured

        schema_to_tables, source_to_schema = build_schema_table_mapping(config)

        # Build actual raw tables mapping from database
        # This is used to validate that staging tables have corresponding raw tables
        actual_raw_tables: dict[str, set[str]] = {}
        for schema, table, _size in result:
            if schema.startswith("raw_") and not table.startswith("_dlt_"):
                if schema not in actual_raw_tables:
                    actual_raw_tables[schema] = set()
                actual_raw_tables[schema].add(table)

        # Raw tables are classified by the scan `dango db clean` uses, so the two always agree
        from dango.utils.orphan_scan import scan_orphans

        scan = scan_orphans(duckdb_path, config)
        orphan_keys = {(s, t) for s, t, _size in scan.orphans}

        configured_tables = []
        orphaned_tables = []
        leftover_notes: list[str] = []  # tables a stopped or earlier full refresh left
        from dango.ingestion.refresh_leftovers import leftover_note

        present = {(s.casefold(), t.casefold()) for s, t, _size in result}

        for schema, table, size in result:
            if schema == "raw" or (schema.startswith("raw") and len(schema) > 3):
                if schema.casefold() in scan.kept_schemas:
                    continue  # reported below: its owner is unclear, `db clean` leaves it alone
                if (schema, table) in scan.kept_tables:
                    continue  # reported below: nothing shows Dango created it
                is_configured = (schema, table) not in orphan_keys
                # Not `raw`/`raw_*` and no source claims it (say `rawhistory`): not Dango's to list
                if not (schema == "raw" or schema.startswith("raw_")) and not is_table_configured(
                    schema, table, schema_to_tables, source_to_schema, actual_raw_tables
                ):
                    continue
            else:
                is_configured = is_table_configured(
                    schema, table, schema_to_tables, source_to_schema, actual_raw_tables
                )
            if is_configured:
                live = (schema.casefold(), schema[4:].casefold()) in present
                note = leftover_note(project_root, schema, table, live)
                if note:
                    leftover_notes.append(note)
                    configured_tables.append((schema, table, size, "⚠️"))
                elif not table.startswith("_dlt_"):
                    configured_tables.append((schema, table, size, "✅"))
            else:
                orphaned_tables.append((schema, table, size))

        for line in scan.kept:
            # a line that already says what `db clean` will do later gets no second verdict
            note = (
                line if "'dango db clean'" in line else f"{line} 'dango db clean' will not drop it."
            )
            console.print(f"[yellow]{escape(note)}[/yellow]", highlight=False)
        if scan.kept:
            console.print()

        # Display configured tables
        if configured_tables:
            table = Table(title="Configured Tables", show_header=True, header_style="bold cyan")
            table.add_column("Schema", style="cyan")
            table.add_column("Table", style="white")
            table.add_column("Size", justify="right")
            table.add_column("Status", justify="center")

            for schema, name, size, status in configured_tables:
                table.add_row(schema, name, size, status)

            console.print(table)
            console.print()
        for note in leftover_notes:
            console.print(f"[yellow]⚠️  {escape(note)}[/yellow]", highlight=False)
        if leftover_notes:
            console.print()

        # Display orphaned tables
        if orphaned_tables:
            table = Table(title="Orphaned Tables", show_header=True, header_style="bold yellow")
            table.add_column("Schema", style="yellow")
            table.add_column("Table", style="white")
            table.add_column("Size", justify="right")
            table.add_column("Status", justify="center")

            for schema, name, size in orphaned_tables:
                table.add_row(schema, name, size, "⚠️")

            console.print(table)
            console.print()
            console.print("[yellow]⚠️  Found orphaned tables (no source config)[/yellow]")
            # `db clean` scans only raw schemas, so it is not promised for `staging` ones
            staging = sum(1 for schema, _name, _size in orphaned_tables if schema == "staging")
            if not staging:
                console.print("Run 'dango db clean' to remove them")
            else:
                if staging < len(orphaned_tables):
                    console.print("Run 'dango db clean' to remove the raw tables listed above")
                console.print(
                    "'dango db clean' does not remove the staging tables listed above; "
                    "they stay unless you drop them with a DuckDB client"
                )
        else:
            console.print("[green]✅ No orphaned tables found[/green]")

    except click.Abort:
        raise
    except Exception as e:
        console.print(
            f"[red]Error:[/red] {rich_error_text((ctx.obj or {}).get('project_root'), e)}"
        )
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e


def _report_orphaned_staging(project_root: Path, config: DangoConfig) -> None:
    """List generated staging files whose source is no longer configured (never deletes)."""
    from dango.config.source_checks import delete_command, find_orphaned_staging_files

    orphans = find_orphaned_staging_files(project_root, [s.name for s in config.sources.sources])
    if not orphans:
        return
    console.print()
    console.print(
        "[yellow]Generated dbt files for sources that are no longer configured "
        "(not deleted):[/yellow]"
    )
    for path in orphans:
        console.print(f"  {path.as_posix()}", markup=False, highlight=False, soft_wrap=True)
    console.print("To remove them, run this from the project folder:")
    for line in delete_command(orphans).splitlines():
        console.print(f"  {line}", markup=False, highlight=False, soft_wrap=True)


def _clear_local_pipeline_states(
    project_root: Path,
    config: DangoConfig,
    pipelines_by_schema: dict[str, set[str]],
    state_dropped: set[str],
) -> None:
    """Remove the local dlt state of pipelines whose warehouse state table was just dropped.

    A name a configured source still uses stays, and so does a directory created in another
    project folder (said in one line). Best effort, never raises.
    """
    try:
        from dango.ingestion.pipeline_cleanup import (
            drop_local_pipeline_state,
            names_to_clear,
            state_note,
        )

        for name in names_to_clear(pipelines_by_schema, state_dropped, config.sources.sources):
            drop = drop_local_pipeline_state(name, project_root)
            note = state_note(name, drop)
            if note:
                console.print(f"[dim]{escape(note)}[/dim]", highlight=False)
    except Exception:
        return


def _report_copies(project_root: Path, copies: dict[tuple[str, str], Path]) -> None:
    """Where the copies of the dropped tables are, and how to load one back."""
    from dango.ingestion.orphan_drop import COPIES_ALIAS
    from dango.validation import quote_identifier

    if not copies:
        return
    folder = next(iter(copies.values())).parent
    try:
        shown = folder.relative_to(project_root).as_posix()
    except ValueError:
        shown = str(folder)
    (schema, table), path = next(iter(copies.items()))
    literal = str(path).replace("'", "''")
    alias = quote_identifier(COPIES_ALIAS)
    name = f"{quote_identifier(schema)}.{quote_identifier(table)}"
    statement = (
        f"ATTACH '{literal}' AS {alias} (READ_ONLY); "
        f"CREATE SCHEMA IF NOT EXISTS {quote_identifier(schema)}; "
        f"CREATE TABLE {name} AS SELECT * FROM {alias}.{name}; "
        f"DETACH {alias};"
    )
    console.print()
    console.print(
        f"A copy of each dropped table was saved in {escape(shown)} (one DuckDB file, "
        f"{escape(path.name)}, with the same schema and table names). To load one back, run on "
        f"data/warehouse.duckdb: {escape(statement)} Delete the folder when you no longer need it.",
        highlight=False,
    )


@db.command("clean")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt")
@click.pass_context
def db_clean(ctx: click.Context, yes: bool) -> None:
    """
    Remove orphaned tables from DuckDB.

    Orphaned tables are tables that exist in DuckDB but have no corresponding
    source configuration in .dango/sources.yml. A copy of each table is saved
    to .dango/db-clean-copies/ before it is dropped.

    Examples:
      dango db clean          Remove orphaned tables (with confirmation)
      dango db clean --yes    Remove without confirmation
    """
    from rich.prompt import Confirm

    from dango.config import get_config

    from ..utils import require_project_context

    console.print("🍡 [bold]Clean Database[/bold]\n")

    try:
        project_root = require_project_context(ctx)
        config = get_config(project_root)
        duckdb_path = project_root / "data" / "warehouse.duckdb"

        if not duckdb_path.exists():
            console.print("[yellow]⚠️  No database found[/yellow]")
            _report_orphaned_staging(project_root, config)
            return

        # Find orphaned tables using shared detection logic
        from dango.utils.orphan_scan import scan_orphans

        scan = scan_orphans(duckdb_path, config)
        orphaned_tables = scan.orphans
        for line in scan.kept:  # unclear owner, or no proof Dango created it: never dropped
            console.print(f"[yellow]{escape(line)} Not dropped.[/yellow]", highlight=False)

        if not orphaned_tables:
            console.print("[green]✅ No orphaned tables found[/green]")
            _report_orphaned_staging(project_root, config)
            return

        # Show orphaned tables
        console.print(f"[yellow]Found {len(orphaned_tables)} orphaned table(s):[/yellow]\n")
        for schema, table, size in orphaned_tables:
            console.print(f"  • {schema}.{table} ({size})")

        console.print()

        from dango.ingestion.pipeline_cleanup import (
            names_to_clear,
            read_state_names,
            will_be_removed,
        )

        state_schemas = [
            schema
            for schema, table, _size in orphaned_tables
            if table == "_dlt_pipeline_state" and schema.startswith("raw_")
        ]
        pipelines_by_schema = read_state_names(duckdb_path, state_schemas)
        planned = [
            name
            for name in names_to_clear(pipelines_by_schema, state_schemas, config.sources.sources)
            if will_be_removed(name, project_root)
        ]
        if planned:
            console.print("[yellow]Local sync state that will also be removed:[/yellow]")
            for name in planned:
                console.print(f"  - {escape(name)}", highlight=False)
            console.print()

        console.print(
            "[dim]A copy of each table is saved to .dango/db-clean-copies/ before it is "
            "dropped.[/dim]"
        )
        console.print()

        # Confirm deletion
        if not yes:
            if not Confirm.ask("Remove these orphaned tables?"):
                console.print("[yellow]Cancelled[/yellow]")
                return

        # One transaction: an interrupted clean changes nothing
        from dango.ingestion.orphan_drop import drop_orphans

        names = [source.name for source in config.sources.sources]
        result = drop_orphans(duckdb_path, orphaned_tables, names, project_root=project_root)

        for schema, table, error in result.failed:
            console.print(f"[red]✗[/red] Failed to drop {schema}.{table}: {escape(str(error))}")
            console.print(f"  Nothing in {schema} was dropped.")
            from dango.exceptions import is_debug_mode

            if is_debug_mode():
                import traceback

                console.print("".join(traceback.format_exception(error)))
        for schema, table in result.dropped:
            console.print(f"[green]✓[/green] Dropped {schema}.{table}")
        if result.history:
            console.print()
            console.print("[dim]Cleaning metadata...[/dim]")
            for name, count in result.history.items():
                console.print(f"[green]✓[/green] Cleaned metadata for '{name}' ({count} entries)")

        _report_copies(project_root, result.copies)

        dropped_count = len(result.dropped)
        state_dropped = {
            schema
            for schema, table in result.dropped
            if schema in pipelines_by_schema and table == "_dlt_pipeline_state"
        }

        _clear_local_pipeline_states(project_root, config, pipelines_by_schema, state_dropped)

        console.print()
        console.print(
            f"[green]✅ Removed {dropped_count}/{len(orphaned_tables)} orphaned table(s)[/green]"
        )
        _report_orphaned_staging(project_root, config)

    except click.Abort:
        raise
    except Exception as e:
        console.print(
            f"[red]Error:[/red] {rich_error_text((ctx.obj or {}).get('project_root'), e)}"
        )
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e


@click.command("validate")
@click.pass_context
def validate(ctx: click.Context) -> None:
    """
    Validate project configuration and setup.

    This command checks:
    - Project directory structure
    - Configuration files (project.yml, sources.yml)
    - Data source configurations
    - dbt setup (dbt_project.yml, profiles.yml, models)
    - Database connectivity (DuckDB)
    - Required dependencies (dlt, dbt, duckdb, etc.)
    - File permissions

    Run this command to ensure your project is properly configured
    before syncing data or running transformations.

    Examples:
      dango validate    Run all validation checks
    """
    from ..utils import require_project_context
    from ..validate import validate_project

    try:
        project_root = require_project_context(ctx)
        summary = validate_project(project_root)

        # Exit with error code if validation failed
        if not summary["is_valid"]:
            raise SystemExit(1)

    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled[/yellow]")
        raise click.Abort() from None
    except SystemExit:
        raise  # Re-raise SystemExit
    except click.Abort:
        raise
    except Exception as e:
        console.print(
            f"[red]Error:[/red] {rich_error_text((ctx.obj or {}).get('project_root'), e)}"
        )
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e
