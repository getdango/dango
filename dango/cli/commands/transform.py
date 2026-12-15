"""dango/cli/commands/transform.py

dbt transformation commands (run, docs, generate).
"""

from typing import Any

import click
from rich.markup import escape

from dango.cli import console
from dango.utils.dbt_log_lock import lock_message_since, log_size
from dango.utils.docker_hints import note_metabase_skipped


@click.command(
    "run", context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False}
)
@click.argument("dbt_args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def run(ctx: click.Context, dbt_args: tuple[str, ...]) -> None:
    """
    Run dbt models (wrapper for dbt build).

    This command works from anywhere within your project directory
    and automatically finds the dbt project.

    Examples:
      dango run                           Run all models
      dango run --select my_model         Run specific model
      dango run --select my_model+        Run model and downstream
      dango run --select tag:marts        Run models with tag
      dango run --full-refresh            Full refresh of incremental models

    Any dbt build arguments are passed through to dbt.
    See 'dbt build --help' for all available options.
    """
    import subprocess
    import time

    from dango.transformation import _dbt_telemetry_env, _get_dbt_executable
    from dango.transformation.build_finalize import finalize_dbt_build, summarize_run_results
    from dango.transformation.build_outcome import stop_signal
    from dango.utils import DbtLock, DbtLockError
    from dango.utils.inferred_tests import failures_are_only_staging_not_null

    from ..scaffold import enforce_scaffold
    from ..utils import require_project_context

    lock = None
    try:
        project_root = require_project_context(ctx)
        dbt_dir = project_root / "dbt"

        if not dbt_dir.exists():
            console.print("[red]Error:[/red] dbt directory not found")
            console.print(f"[dim]Expected: {dbt_dir}[/dim]")
            raise click.Abort()

        enforce_scaffold(project_root, "run")

        # Build dbt command
        cmd = [
            _get_dbt_executable(),
            "build",
            "--project-dir",
            str(dbt_dir),
            "--profiles-dir",
            str(dbt_dir),
        ]
        if dbt_args:
            # Filter out --yes/-y flags that dbt doesn't accept
            filtered_args = [a for a in dbt_args if a not in ("--yes", "-y")]
            if filtered_args:
                cmd.extend(filtered_args)

        # Try to acquire lock before running dbt
        try:
            lock = DbtLock(
                project_root=project_root,
                source="cli",
                operation=f"dbt build {' '.join(dbt_args) if dbt_args else ''}",
            )
            lock.acquire()
        except DbtLockError as e:
            console.print(f"[red]Error:[/red] {escape(str(e))}")
            raise click.Abort() from e

        console.print(f"[dim]Running: {' '.join(cmd)}[/dim]\n")

        # Stop Metabase on cloud to prevent DuckDB lock conflicts during dbt writes
        from dango.platform.common.metabase_lifecycle import (
            start_metabase_after_writes,
            stop_metabase_for_writes,
        )

        _metabase_was_stopped = stop_metabase_for_writes(project_root)
        try:
            # Run dbt command from dbt directory for correct path resolution
            log_offset = log_size(dbt_dir)
            build_started = time.time()
            result = subprocess.run(cmd, cwd=str(dbt_dir), env=_dbt_telemetry_env())
        finally:
            if _metabase_was_stopped:
                start_metabase_after_writes(project_root)

        # Release lock after dbt write completes — subsequent operations
        # (finalize_dbt_build) doesn't touch DuckDB.
        if lock is not None and lock._acquired:
            try:
                lock.release()
            except Exception:  # noqa: BLE001
                pass

        build_ok = result.returncode == 0

        # Record model status after every build (failures included), then on
        # success sync schema.yml files and refresh Metabase.
        if build_ok:
            console.print("\n[dim]Updating schema.yml files...[/dim]")
        post = finalize_dbt_build(project_root, success=build_ok)

        if not build_ok:
            console.print(f"\n[red]dbt build failed with exit code {result.returncode}[/red]")
            if (stopped_by := stop_signal(result.returncode)) is not None:
                console.print(
                    f"[yellow]dbt was stopped by the system (signal {stopped_by}), often because "
                    "the computer ran out of memory. This does not point to a problem in your "
                    "models. Close other programs to free memory, then run dango run again."
                    "[/yellow]"
                )
            if busy := lock_message_since(dbt_dir, log_offset):
                console.print(f"[yellow]{escape(busy)}[/yellow]")
            failed = (summarize_run_results(project_root, since=build_started) or {}).get(
                "failed", []
            )
            if failures_are_only_staging_not_null(project_root, failed):
                console.print(
                    "\nThese checks may have been generated from a sample of your data. To make "
                    "them warnings instead, add `config: {severity: warn}` to each one in "
                    "dbt/models/staging/stg_<source>.yml, or delete the check.",
                    highlight=False,
                )
            raise click.Abort()

        warned = [
            n["name"]
            for n in (summarize_run_results(project_root, since=build_started) or {}).get(
                "nodes", []
            )
            if n["resource_type"] == "test" and n["status"].lower() == "warn"
        ]
        if warned:
            console.print(
                f"\n[yellow]Note:[/yellow] the build succeeded. {len(warned)} data check(s) "
                "raised a warning (warnings do not stop the run): "
                f"{escape(', '.join(warned))}. Checks Dango generated from a sample of your "
                "data are warn-only; they are in dbt/models/staging/.",
                highlight=False,
            )

        # Metabase is restarted after the dbt write phase, so it's available
        # for refresh on both local and cloud.
        console.print("\n[dim]Refreshing Metabase connection...[/dim]")
        if post["metabase"] == "refreshed":
            console.print("[green]✓ Metabase connection refreshed[/green]")
            if post["metabase_schema_synced"]:
                console.print("[green]✓ Metabase schema synced[/green]")
        elif post.get("metabase_docker_unavailable"):
            note_metabase_skipped(console)
        else:
            console.print("[dim]ℹ Metabase not running (will sync when started)[/dim]")

    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled[/yellow]")
        raise click.Abort() from None
    except click.Abort:
        raise
    except Exception as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}")
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e
    finally:
        if lock is not None and lock._acquired:
            try:
                lock.release()
            except Exception:  # noqa: BLE001
                pass


@click.command("docs")
@click.pass_context
def docs(ctx: click.Context) -> None:
    """
    Generate dbt documentation (wrapper for dbt docs generate).

    This command generates documentation for your dbt models, sources, and tests.
    After generation, view docs at http://localhost:{port}/catalog (if platform is running).

    Examples:
      dango docs          Generate documentation
      dango start         Then view at http://localhost:{port}/catalog
    """
    import subprocess

    from dango.config import ConfigLoader
    from dango.transformation import _dbt_telemetry_env, _get_dbt_executable
    from dango.transformation.dbt_profile import ensure_profiles_quietly

    from ..utils import require_project_context

    try:
        project_root = require_project_context(ctx)
        dbt_dir = project_root / "dbt"

        if not dbt_dir.exists():
            console.print("[red]Error:[/red] dbt directory not found")
            console.print(f"[dim]Expected: {dbt_dir}[/dim]")
            raise click.Abort()
        ensure_profiles_quietly(project_root)  # a git clone has none (Dango's .gitignore)

        console.print("[dim]Generating dbt documentation...[/dim]\n")

        # Build dbt command
        cmd = [
            _get_dbt_executable(),
            "docs",
            "generate",
            "--project-dir",
            str(dbt_dir),
            "--profiles-dir",
            str(dbt_dir),
        ]

        # Run dbt command from dbt directory for correct path resolution
        log_offset = log_size(dbt_dir)
        result = subprocess.run(cmd, cwd=str(dbt_dir), env=_dbt_telemetry_env())

        if result.returncode != 0:
            console.print(
                f"\n[red]dbt docs generate failed with exit code {result.returncode}[/red]"
            )
            if busy := lock_message_since(dbt_dir, log_offset):
                console.print(f"[yellow]{escape(busy)}[/yellow]")
            raise click.Abort()

        console.print()
        console.print("[green]✓ Documentation generated successfully[/green]")
        console.print()

        # Get platform port from config for proxy URL
        config_loader = ConfigLoader(project_root)
        config = config_loader.load_config()
        platform_port = config.platform.port
        dbt_docs_url = f"http://localhost:{platform_port}/catalog"

        # Check if platform is running
        import socket

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        platform_running = sock.connect_ex(("127.0.0.1", platform_port)) == 0
        sock.close()

        if platform_running:
            console.print(f"[bold]View documentation:[/bold] [cyan]{dbt_docs_url}[/cyan]")
        else:
            console.print("[dim]To view documentation:[/dim]")
            console.print("  1. Start platform: [cyan]dango start[/cyan]")
            console.print(f"  2. Open browser: [cyan]{dbt_docs_url}[/cyan]")

        console.print()

    except KeyboardInterrupt:
        console.print("\n[yellow]Cancelled[/yellow]")
        raise click.Abort() from None
    except click.Abort:
        raise
    except Exception as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}")
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e


@click.command("generate")
@click.option("--models", is_flag=True, help="Generate dbt staging models")
@click.option(
    "--all", "generate_all", is_flag=True, help="Generate all dbt artifacts (models + schema)"
)
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite customized models too (ignore the auto-generated marker comment)",
)
@click.pass_context
def generate(ctx: click.Context, models: bool, generate_all: bool, force: bool) -> None:
    """
    Generate dbt models and artifacts from data sources.

    This command introspects your DuckDB warehouse and automatically generates:
    - Staging models (stg_*.sql) with deduplication logic
    - Schema definitions (schema.yml) with tests and documentation

    Models with the "-- Auto-generated by Dango" marker comment removed are
    treated as customized and skipped, unless --force is passed.

    Examples:
      dango generate --models      Generate staging models only
      dango generate --all         Generate models + schema.yml
      dango generate --force       Also overwrite customized models

    Note: Run 'dango sync' first to load data into DuckDB
    """
    from rich.table import Table

    from dango.config import get_config
    from dango.transformation.generator import DbtModelGenerator
    from dango.transformation.sources_file import report_source_notices

    from ..utils import require_project_context

    console.print("🍡 [bold]Generating dbt Models[/bold]\n")

    try:
        project_root = require_project_context(ctx)
        config = get_config(project_root)

        # Get enabled sources
        sources = config.sources.get_enabled_sources()

        if not sources:
            console.print("[yellow]No enabled sources found[/yellow]")
            console.print("\nRun 'dango source add' to add sources")
            return

        # Default to --all if no flag specified
        if not models and not generate_all:
            generate_all = True

        console.print(f"Generating models for {len(sources)} source(s)...")
        console.print()

        # Initialize generator
        generator = DbtModelGenerator(project_root)

        # Respect the auto-generated marker by default — same contract as
        # the post-sync path. --force bypasses it.
        summary = generator.generate_all_models(
            sources=sources,
            generate_schema_yml=generate_all,
            skip_customized=not force,
        )

        # Display results
        generated_items: list[dict[str, Any]] = summary.get("generated") or []
        if generated_items:
            console.print("[green]✅ Generated Models:[/green]\n")

            table = Table(show_header=True, header_style="bold cyan")
            table.add_column("Source", style="white")
            table.add_column("Columns", style="dim")
            table.add_column("Dedup Strategy", style="cyan")
            table.add_column("Files", style="dim")

            for item in generated_items:
                source_name = item["source"]
                item_models = item.get("models", [])

                # For each model generated for this source
                for model in item_models:
                    files = "model"
                    if item.get("schema"):
                        files += " + schema"

                    table.add_row(
                        f"{source_name} ({model['endpoint']})",
                        str(model.get("columns", "N/A")),
                        model.get("dedup_strategy", "N/A"),
                        files,
                    )

            console.print(table)
            console.print()

        if summary["skipped"]:
            console.print("[yellow]⚠️  Skipped:[/yellow]\n")
            for item in summary["skipped"]:
                console.print(f"  • {item['source']}: {item['reason']}")
            console.print()

        # A generation error is printed once, in the Errors list below
        report_source_notices(
            console,
            project_root,
            [n for n in summary.get("source_notices", []) if "error" not in n],
        )

        if summary["errors"]:
            console.print("[red]❌ Errors:[/red]\n")
            for item in summary["errors"]:
                console.print(f"  • {item['source']}: {escape(str(item['error']))}")
            console.print()

        # Summary
        console.print("[bold]Summary:[/bold]")
        console.print(f"  Generated: {len(summary['generated'])}")
        console.print(f"  Skipped: {len(summary['skipped'])}")
        console.print(f"  Errors: {len(summary['errors'])}")

        # Next steps
        if summary["generated"]:
            console.print()
            console.print("[cyan]Next steps:[/cyan]")
            console.print("  1. Review generated models in dbt/models/staging/")
            console.print("  2. Run: [bold]cd dbt && dbt run[/bold]")
            console.print("  3. Run: [bold]dbt test[/bold]")
            console.print("  4. View docs: [bold]dbt docs generate && dbt docs serve[/bold]")

    except click.Abort:
        raise
    except Exception as e:
        console.print(f"[red]Error:[/red] {escape(str(e))}")
        from dango.exceptions import is_debug_mode

        if is_debug_mode():
            import traceback

            console.print(traceback.format_exc())
        raise click.Abort() from e
