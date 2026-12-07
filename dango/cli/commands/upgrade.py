"""dango/cli/commands/upgrade.py

Local Dango upgrade command and PyPI version cache helper.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import click
from rich.markup import escape

from dango.cli import console
from dango.cli.utils import safe_confirm
from dango.utils.redact import redact_patterns
from dango.utils.stdio import utf8_stdio_env
from dango.utils.tls_errors import is_certificate_error_text, print_certificate_guidance

_VERSION_CACHE_TTL = 86400  # 24 hours in seconds
_NEGATIVE_CACHE_TTL = 300  # 5 minutes — avoid hammering a down PyPI


def get_latest_version_cached(project_root: Path, *, force_refresh: bool = False) -> str | None:
    """Check PyPI for the latest getdango version, with 24h file cache.

    Returns the latest version string, or ``None`` if the check fails.
    Cache location: ``.dango/state/version_check.json``.

    Negative results (PyPI unreachable) are cached for 5 minutes to avoid
    repeated slow network calls on every ``dango status`` invocation.

    ``force_refresh`` (``dango upgrade``) ignores the cache and always asks PyPI. A successful
    answer refreshes the cache; a failed one leaves it as it was.
    """
    import json
    from datetime import datetime, timezone

    cache_path = project_root / ".dango" / "state" / "version_check.json"

    # Try cache first
    if cache_path.exists() and not force_refresh:
        try:
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            checked_at = datetime.fromisoformat(data["checked_at"])
            age = (datetime.now(timezone.utc) - checked_at).total_seconds()
            cached_version: str | None = data.get("version")
            ttl = _VERSION_CACHE_TTL if cached_version else _NEGATIVE_CACHE_TTL
            if age < ttl:
                return cached_version
        except Exception:  # noqa: BLE001
            pass  # Corrupt cache — fall through to PyPI

    # Fetch from PyPI
    from dango.platform.cloud.server_status import check_latest_pypi_version

    latest = check_latest_pypi_version(certificate_hint=True)
    if latest is None and force_refresh:
        return None  # keep the cached answer for the passive update notice
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(
                {
                    "version": latest,
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
    except OSError:
        pass  # Non-critical — can't write cache
    return latest


_ACCESS_MARKERS = ("winerror 5", "winerror 32", "access is denied", "errno 13", "permission denied")


def _is_access_error(text: str) -> bool:
    """True when pip's output reports a permission or locked-file failure."""
    lowered = text.lower()
    return any(marker in lowered for marker in _ACCESS_MARKERS)


def _pip_command(target_version: str) -> str:
    """The pip command for Dango's own interpreter (not whichever ``python`` is first on PATH)."""
    return f'"{sys.executable}" -m pip install getdango=={target_version}'


def _print_access_guidance(target_version: str) -> None:
    """Manual steps after pip could not write files (a locked ``dango.exe`` on Windows)."""
    if sys.platform == "win32":
        console.print()
        console.print("[bold]The running dango.exe cannot be replaced while it is in use.[/bold]")
        console.print(
            "  1. Run [cyan]dango stop[/cyan] and close other dango, Marimo and web windows."
        )
        console.print("  2. Open a new terminal and run:")
        console.print(f"     [cyan]{escape(_pip_command(target_version))}[/cyan]")
        console.print("  3. Run [cyan]dango start[/cyan] (it applies any pending migrations).")
    else:
        console.print()
        console.print(
            "[bold]pip could not write to this Python environment (permission problem).[/bold]"
        )
        console.print(
            "  Use the virtual environment Dango was installed in, or fix the permissions, "
            "then run the upgrade again."
        )


#: Pre-upgrade safety copies kept in ``.dango/backups/`` (oldest removed first).
_SAFETY_COPIES_KEPT = 3


def _pre_upgrade_safety_copy(project_root: Path) -> Path:
    """Copy ``.dango/*.db`` (checkpointed, plus any ``-wal``/``-shm``) and ``.dango/*.yml`` aside.

    Writes ``.dango/backups/pre-upgrade-<UTC timestamp>/`` and keeps the newest
    :data:`_SAFETY_COPIES_KEPT` copies.  Raises ``OSError`` if the copy cannot be made.
    """
    import secrets
    import sqlite3
    from datetime import datetime, timezone

    dango_dir = project_root / ".dango"
    backups = dango_dir / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = backups / f"pre-upgrade-{stamp}"
    if dest.exists():
        dest = backups / f"pre-upgrade-{stamp}-{secrets.token_hex(3)}"
    dest.mkdir()
    try:
        for db in sorted(dango_dir.glob("*.db")):
            try:
                conn = sqlite3.connect(str(db))
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    conn.close()
            except sqlite3.Error:
                pass  # the sidecars below are copied with the database instead
            for path in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
                if path.is_file():
                    shutil.copy2(path, dest / path.name)
        from dango.platform.cloud.backup import METABASE_CONFIG_FILE, _write_sanitized_metabase_yaml

        for yml in sorted(dango_dir.glob("*.yml")):
            if not yml.is_file():
                continue
            if yml.name == Path(METABASE_CONFIG_FILE).name:
                # Copies never hold the Metabase administrator password.
                try:
                    _write_sanitized_metabase_yaml(yml, dest / yml.name)
                except ValueError:
                    console.print(
                        "[yellow]Warning:[/yellow] metabase.yml left out of the safety copy "
                        "(its YAML could not be safely sanitized)."
                    )
                continue
            shutil.copy2(yml, dest / yml.name)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    # Only generated names (timestamp, optional random suffix) are ever pruned, never a
    # directory the user made, and the copy just made is never pruned.
    generated = re.compile(r"pre-upgrade-\d{8}T\d{6}Z(-[0-9a-f]{6})?")
    copies = sorted(
        p for p in backups.iterdir() if p.is_dir() and p != dest and generated.fullmatch(p.name)
    )
    for old in copies[: max(0, len(copies) - (_SAFETY_COPIES_KEPT - 1))]:
        shutil.rmtree(old, ignore_errors=True)
    return dest


def _validate_version(version_str: str) -> None:
    """Validate version string format (X.Y.Z).

    Raises:
        click.BadParameter: If the version string is invalid.
    """
    if not re.fullmatch(r"\d+\.\d+\.\d+", version_str):
        raise click.BadParameter(
            f"Invalid version: {version_str!r}. Expected format: X.Y.Z (e.g. 1.2.3)"
        )


@click.command()
@click.option(
    "--version",
    "target_version",
    default=None,
    help="Specific version to install (e.g. 1.2.3). Defaults to latest on PyPI.",
)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompts.")
@click.pass_context
def upgrade(ctx: click.Context, target_version: str | None, yes: bool) -> None:
    """Upgrade Dango to the latest version (or a specific version).

    Upgrades the ``getdango`` package via pip, then runs any pending
    database migrations.  Restart services with ``dango start`` after
    upgrading.
    """
    from ..utils import require_project_context

    project_root = require_project_context(ctx)

    # Validate --version early (before network call)
    if target_version is not None:
        _validate_version(target_version)

    # Get current version
    from dango import __version__ as current_version

    # Determine target version
    if target_version is None:
        console.print("[bold]Checking for updates...[/bold]")
        latest = get_latest_version_cached(project_root, force_refresh=True)
        if latest is None:
            console.print(
                "[red]Error:[/red] Could not determine latest version from PyPI.\n"
                "Specify a version with [bold]--version X.Y.Z[/bold]."
            )
            raise SystemExit(1)
        target_version = latest

    # Compare versions
    from packaging.version import Version

    if Version(current_version) == Version(target_version):
        console.print(f"[green]Already at version {current_version} — no upgrade needed.[/green]")
        return

    if Version(current_version) > Version(target_version):
        direction = "downgrade"
    else:
        direction = "upgrade"

    # Display version change
    console.print(f"  Current version: [cyan]{current_version}[/cyan]")
    console.print(f"  Target version:  [cyan]{target_version}[/cyan]")
    if direction == "downgrade":
        console.print("  [yellow]Note: This is a downgrade.[/yellow]")
    console.print()

    # Pre-flight: verify pip is available
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "--version"],
            env=utf8_stdio_env(),
            capture_output=True,
            check=True,
            timeout=10,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        console.print(
            "[red]Error:[/red] pip is not available. "
            "Ensure pip is installed in the current Python environment."
        )
        raise SystemExit(1) from exc

    # Pre-flight: check disk space (warn if < 200 MB free)
    try:
        usage = shutil.disk_usage(sys.prefix)
        free_mb = usage.free // (1024 * 1024)
        if free_mb < 200:
            console.print(
                f"[yellow]Warning:[/yellow] Low disk space ({free_mb} MB free). Upgrade may fail."
            )
    except OSError:
        pass  # Non-critical

    # Confirmation prompts (unless --yes)
    if not yes:
        console.print("[dim]Tip: Run 'dango stop' first if services are running.[/dim]")
        if safe_confirm("Pause to create a manual backup first?", default=True):
            console.print(
                "\n  Copy your [cyan].dango/[/cyan] directory or run your "
                "backup procedure in another terminal, then continue.\n"
            )
            if not safe_confirm("Ready to proceed with upgrade?"):
                console.print("[yellow]Upgrade cancelled.[/yellow]")
                return
        elif not safe_confirm(f"Proceed with {direction}?"):
            console.print("[yellow]Upgrade cancelled.[/yellow]")
            return

    # Checked before the safety copy below creates .dango/backups/ itself.
    from dango.security.legacy_backup_artifacts import legacy_backup_artifact_warning

    legacy_warning = legacy_backup_artifact_warning(project_root)

    # Safety copy of the databases and config before anything changes (also with --yes).
    try:
        safety = _pre_upgrade_safety_copy(project_root)
    except OSError as exc:
        console.print(
            f"[red]Error:[/red] Could not create the pre-upgrade safety copy of .dango/: {escape(str(exc))}\n"
            "Upgrade aborted; nothing was changed."
        )
        raise click.Abort() from exc
    console.print(f"Safety copy of .dango databases and config: {safety.relative_to(project_root)}")

    # Run pip install
    console.print()
    if sys.platform == "win32":
        console.print(
            "[dim]Windows: if pip reports 'Access is denied', close other dango windows and "
            f"run '{escape(_pip_command(target_version))}' from a new terminal.[/dim]"
        )
    console.print(f"[bold]Installing getdango=={target_version}...[/bold]")

    try:
        pip_result = subprocess.run(
            [sys.executable, "-m", "pip", "install", f"getdango=={target_version}", "--quiet"],
            env=utf8_stdio_env(),
            capture_output=True,
            text=True,
            timeout=300,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        console.print("[red]Error:[/red] pip install timed out after 5 minutes.")
        raise SystemExit(1) from exc

    if pip_result.returncode != 0:
        console.print("[red]Error:[/red] pip install failed.")
        stderr = redact_patterns(pip_result.stderr.strip())
        if stderr:
            for line in stderr.splitlines()[-5:]:
                console.print(f"  [dim]{escape(line)}[/dim]")
        if is_certificate_error_text(stderr):
            print_certificate_guidance(console)
        elif _is_access_error(stderr):
            _print_access_guidance(target_version)
        raise SystemExit(1)

    console.print(f"  [green]Installed getdango=={target_version}[/green]")

    # Run pending migrations
    console.print("[bold]Running database migrations...[/bold]")
    try:
        from dango.migrations import apply_all_pending

        migration_results = apply_all_pending(project_root)
        total_applied = sum(len(v) for v in migration_results.values())
        if total_applied == 0:
            console.print("  [green]No pending migrations.[/green]")
        else:
            for db_name, applied in migration_results.items():
                if applied:
                    console.print(
                        f"  [green]Applied {len(applied)} migration(s) to {db_name}[/green]"
                    )
    except Exception as exc:
        console.print(f"[red]Migration error:[/red] {escape(str(exc))}")
        console.print(
            "\n[yellow]The package was upgraded but migrations failed.[/yellow]\n"
            f"The databases and config from before the upgrade are in {safety.relative_to(project_root)}.\n"
            "Otherwise, try running [bold]dango migrate run[/bold] manually."
        )
        raise SystemExit(1) from exc

    # Record the offline half of the legacy Metabase credential migration.
    # Completion deliberately waits for ``dango start`` when Docker and
    # Metabase are available; preparation must never make the package upgrade
    # fail after its database migrations have succeeded.
    try:
        from dango.platform.common.metabase_credential_migration import (
            prepare_metabase_credential_migration,
        )

        preparation = prepare_metabase_credential_migration(project_root)
        if preparation.get("status") == "prepared":
            console.print(
                "[yellow]Legacy Metabase credentials will be secured on the next "
                "[bold]dango start[/bold].[/yellow]"
            )
        elif preparation.get("status") == "failed_non_destructive":
            console.print(
                "[yellow]Warning:[/yellow] Metabase credential preparation did not "
                "complete. Run [bold]dango start[/bold] after upgrade to retry safely."
            )
    except Exception:
        console.print(
            "[yellow]Warning:[/yellow] Metabase credential preparation did not complete. "
            "Run [bold]dango start[/bold] after upgrade to retry safely."
        )

    # Existing projects need the same additive local-artifact protections as
    # projects created with the current initializer.  This must never turn a
    # successful package upgrade into a failure.
    try:
        from dango.config.credentials import ensure_sensitive_artifact_gitignores

        if ensure_sensitive_artifact_gitignores(project_root):
            console.print("[dim]Added sensitive local-artifact ignore rules to .gitignore.[/dim]")
    except Exception:
        console.print(
            "[yellow]Warning:[/yellow] Could not update .gitignore with sensitive local-artifact "
            "rules. Run [bold]dango start[/bold] to retry safely."
        )

    if legacy_warning:
        console.print(f"[yellow]Warning:[/yellow] {legacy_warning}")

    # Success
    console.print()
    console.print(
        f"[green]Upgrade complete:[/green] "
        f"[cyan]{current_version}[/cyan] → [cyan]{target_version}[/cyan]"
    )
    console.print()
    console.print("Restart services with [bold]dango start[/bold] to use the new version.")
