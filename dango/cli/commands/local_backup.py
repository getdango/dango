"""dango/cli/commands/local_backup.py

Local backup management for Dango projects.

Command hierarchy::

    dango backup                    — List local backup archives
    dango backup restore FILE       — Restore from a local backup archive
"""

from __future__ import annotations

import os
import shlex
import shutil
import tarfile
import tempfile
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import click
from rich.markup import escape

from dango.cli import console
from dango.cli.commands.local_backup_files import (
    RestoreState,
    add_tree,
    clear_sidecar,
    is_backup_member,
    is_inside,
    is_safe_member_path,
    member_rel_path,
    replace_file,
)
from dango.cli.commands.local_backup_partials import (
    DAMAGED_ARCHIVE_ERRORS,
    archive_error_text,
    finished_name,
    part_suffix,
    parts_notice,
    refusal_before_restore,
)
from dango.cli.utils import require_project_context, safe_confirm
from dango.platform.cloud.backup import (
    BACKUP_DIRS,
    BACKUP_FILES,
    DATABASE_FILES,
    METABASE_CONFIG_FILE,
    _sanitized_metabase_yaml,
    _sanitized_metabase_yaml_text,
    wal_sidecar_names,
)
from dango.platform.cloud.backup_destination import CLOUD_CONFIG_FILE
from dango.platform.cloud.backup_restore import (
    AUTH_CONFIG_FILE,
    AUTH_CONFIG_MAX_BYTES,
    AUTH_CONFIG_OVERSIZED_WARNING,
    AUTH_CONFIG_SKIPPED_WARNING,
    WAREHOUSE_FILE,
    auth_config_keeps_auth_on,
    unsafe_tar_members,
)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _checkpoint_database(db_path: Path) -> bool:
    """Fold a database's WAL into its main file.  Returns False if that is not possible."""
    import sqlite3

    import duckdb

    try:
        if db_path.suffix == ".duckdb":
            duck = duckdb.connect(str(db_path))
            try:
                duck.execute("CHECKPOINT")
            finally:
                duck.close()
            return True
        lite = sqlite3.connect(str(db_path))
        try:
            busy = lite.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            lite.close()
        return busy is not None and busy[0] == 0
    except (duckdb.Error, sqlite3.Error, OSError):
        return False


def _live_sidecars(project_root: Path, fpath: str) -> list[str]:
    """Return the relative WAL sidecar paths of *fpath* that exist (non-empty) in the project."""
    return [
        s
        for s in wal_sidecar_names(fpath)
        if (project_root / s).is_file() and (project_root / s).stat().st_size > 0
    ]


def _create_safety_backup(project_root: Path) -> Path | None:
    """Create a safety backup before restore. Returns path or None on failure.

    The name is unique. Written under a ``.part`` name and renamed when complete, so a stopped
    restore never leaves a ``.tar.gz`` that is cut off.
    """
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = project_root / ".dango" / "backups"
    safety_path: Path | None = None

    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        if note := parts_notice(backup_dir, remove=True):
            console.print(note)
        fd, name = tempfile.mkstemp(
            prefix=f"pre-restore-{timestamp}-", suffix=f".tar.gz{part_suffix()}", dir=backup_dir
        )
        safety_path = Path(name)
        # dereference: tarfile would store a second (hard linked) name of a file as a link
        # member, which a restore refuses.  Symlinks are left out by add_tree itself.
        with (
            os.fdopen(fd, "wb") as handle,
            tarfile.open(fileobj=handle, mode="w:gz", dereference=True) as tf,
        ):
            # Committed writes may still live only in a WAL, which the restore
            # deletes: fold it in, or keep the WAL in the archive.
            carried: list[str] = []
            for db_path in DATABASE_FILES:
                sidecars = _live_sidecars(project_root, db_path)
                if (project_root / db_path).is_file() and sidecars:
                    if not _checkpoint_database(project_root / db_path):
                        console.print(
                            f"[yellow]Warning:[/yellow] Could not checkpoint {db_path}; "
                            "its WAL files are included in the safety backup."
                        )
                        carried.extend(sidecars)
            for fpath in BACKUP_FILES:
                src = project_root / fpath
                if src.is_file():
                    tf.add(os.path.realpath(src), arcname=fpath)
            metabase_source = project_root / METABASE_CONFIG_FILE
            if metabase_source.exists():
                try:
                    sanitized = _sanitized_metabase_yaml(metabase_source).encode()
                    info = tarfile.TarInfo(METABASE_CONFIG_FILE)
                    info.size = len(sanitized)
                    tf.addfile(info, BytesIO(sanitized))
                except ValueError:
                    console.print(
                        "[yellow]Warning:[/yellow] Metabase metadata omitted because its YAML "
                        "could not be safely sanitized."
                    )
            for dpath in BACKUP_DIRS:
                src = project_root / dpath
                if src.is_dir():
                    add_tree(tf, src.resolve(), dpath)
            for sidecar in carried:
                tf.add(os.path.realpath(project_root / sidecar), arcname=sidecar)
        finished = finished_name(safety_path)
        os.replace(safety_path, finished)
        return finished
    except (OSError, tarfile.TarError) as exc:
        if safety_path is not None:
            safety_path.unlink(missing_ok=True)
        console.print(
            f"[yellow]Warning:[/yellow] Could not create safety backup: {escape(str(exc))}"
        )
        return None
    except BaseException:
        if safety_path is not None:
            safety_path.unlink(missing_ok=True)
        raise


def _write_streamed(
    src_f: Any, dest: Path, before_replace: Any, rel_path: str, replaced: list[str]
) -> None:
    """Stream *src_f* to ``<dest>.restore-tmp`` in chunks, then atomically replace *dest*.

    *before_replace* runs after the copy succeeded, just before the rename.  On any
    failure the temporary file is removed and *dest* is not replaced.  *rel_path* is in
    *replaced* afterwards exactly when the rename happened, even if an interrupt arrives
    right after it: it is added before the rename and taken back only if the temporary
    file is still there.
    """
    tmp = dest.with_name(dest.name + ".restore-tmp")
    before = len(replaced)
    try:
        with open(tmp, "wb") as out:
            shutil.copyfileobj(src_f, out, 1024 * 1024)
        before_replace()
        replaced.append(rel_path)
        replace_file(tmp, dest)
    except BaseException:
        if os.path.lexists(tmp):
            del replaced[before:]
        tmp.unlink(missing_ok=True)
        raise


def _extract_archive(
    archive_path: Path, project_root: Path, *, keep_wal_suffix: str = ""
) -> list[str]:
    """Extract backup archive, mapping server paths to local project paths.

    Only backup members are written (``BACKUP_FILES``, files under ``BACKUP_DIRS``,
    the manifest and Metabase metadata); anything else, including ``.env`` and
    ``.dlt/secrets.toml``, is skipped and listed.  Metabase H2 files (metabase/) are
    skipped — they are Docker volume paths not relevant locally.  On a cloud server an
    ``auth.yml`` that would turn authentication off is not restored.  Each file is
    streamed to a temporary file and renamed into place.  Unsafe names
    (:func:`is_safe_member_path`) and paths that resolve outside *project_root* (for
    example through a symlink) are not written; their relative paths are returned so the
    caller can report an incomplete restore.
    The dlt state is moved aside before the warehouse is renamed into place, and stays aside
    once it is replaced, even if a later step fails or is interrupted (that error propagates).
    A restore that is killed leaves the marker that makes syncs refuse (:class:`RestoreState`).
    """
    from dango.config.helpers import is_running_on_cloud

    on_server = is_running_on_cloud()
    resolved_root = project_root.resolve()
    state = RestoreState(project_root, archive_path, on_server)
    replaced: list[str] = []
    state_failure: Exception | None = None
    skipped: list[str] = []
    rejected: list[str] = []
    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            # Skip Metabase H2 files (Docker volume data), whatever the archive's top-level dir.
            members = [
                m
                for m in tf.getmembers()
                if member_rel_path(m.name).rstrip("/").split("/", 1)[0] != "metabase" and m.isfile()
            ]
            # Where each member lands; a WAL carried by the archive (safety backup) is kept.
            # Other names are never resolved: a network path would be contacted on Windows.
            carried = {
                (project_root / rel).resolve()
                for rel in (member_rel_path(m.name) for m in members)
                if is_backup_member(rel) and is_safe_member_path(rel)
            }
            warehouse = state.check_names([member_rel_path(m.name) for m in members])
            if warehouse and is_inside((project_root / WAREHOUSE_FILE).resolve(), resolved_root):
                state.begin()  # a warehouse linked outside the project is skipped below
            for member in members:
                rel_path = member_rel_path(member.name)
                if rel_path == CLOUD_CONFIG_FILE:  # an older archive's copy describes the server
                    console.print(
                        f"[dim]Kept this machine's {CLOUD_CONFIG_FILE} (not restored).[/dim]"
                    )
                    continue
                if not is_backup_member(rel_path):
                    rejected.append(rel_path)
                    continue
                # Defend against path traversal: unsafe names, then links leading outside.
                if not is_safe_member_path(rel_path):
                    skipped.append(rel_path)
                    continue
                dest = (project_root / rel_path).resolve()
                if not is_inside(dest, resolved_root):
                    skipped.append(rel_path)
                    continue
                src_f = tf.extractfile(member)
                if src_f is None:
                    continue
                if rel_path == AUTH_CONFIG_FILE and member.size > AUTH_CONFIG_MAX_BYTES:
                    console.print(f"[yellow]Warning:[/yellow] {AUTH_CONFIG_OVERSIZED_WARNING}")
                    continue
                if rel_path in (METABASE_CONFIG_FILE, AUTH_CONFIG_FILE):
                    text = src_f.read(1024 * 1024).decode(errors="replace")
                    if rel_path == AUTH_CONFIG_FILE and on_server:
                        if not auth_config_keeps_auth_on(text):
                            console.print(
                                f"[yellow]Warning:[/yellow] {AUTH_CONFIG_SKIPPED_WARNING}"
                            )
                            continue
                    if rel_path == METABASE_CONFIG_FILE:
                        try:
                            text = _sanitized_metabase_yaml_text(text)
                        except ValueError:
                            console.print(
                                "[yellow]Warning:[/yellow] Metabase metadata omitted because its "
                                "YAML could not be safely sanitized."
                            )
                            continue
                    src_f = BytesIO(text.encode())

                def clear_sidecars(rel: str = rel_path, target: Path = dest) -> None:
                    """Clear the live WAL sidecars of the database being replaced."""
                    # A leftover live WAL would be replayed into the restored database.
                    # The database type comes from its logical name; the sidecars sit
                    # next to the file actually written (which may be a symlink target).
                    sides = [Path(str(target) + s[len(rel) :]) for s in wal_sidecar_names(rel)]
                    if rel in warehouse:
                        state.before_warehouse(sides)
                    for side in sides:
                        if side not in carried:
                            clear_sidecar(side, keep_wal_suffix)

                dest.parent.mkdir(parents=True, exist_ok=True)
                _write_streamed(src_f, dest, clear_sidecars, rel_path, replaced)
    finally:
        # Newer dlt state beside the restored warehouse would make later syncs skip rows.
        state_failure = state.finish(any(rel in state.warehouse for rel in replaced))
    if state_failure is not None:
        raise state_failure
    if rejected:
        console.print(
            "[yellow]Warning:[/yellow] Skipped archive entries that are not part of a Dango "
            "backup (secrets such as .env are never restored):"
        )
        for rel_path in rejected:
            console.print(f"  {escape(rel_path)}")
    return skipped


# ---------------------------------------------------------------------------
# backup group
# ---------------------------------------------------------------------------


@click.group("backup", invoke_without_command=True)
@click.pass_context
def backup_group(ctx: click.Context) -> None:
    """Manage local backup archives.

    Without a subcommand, lists backups in .dango/backups/.

    Commands:
      restore    Restore from a local backup archive
    """
    if ctx.invoked_subcommand is not None:
        return

    project_root = require_project_context(ctx)
    backup_dir = project_root / ".dango" / "backups"

    if not backup_dir.exists():
        console.print("[yellow]No backups found.[/yellow]")
        console.print(
            "Backups are stored in [bold].dango/backups/[/bold]. "
            "Use [bold]dango remote backup[/bold] for cloud server backups."
        )
        return

    archives = sorted(
        (p for p in backup_dir.glob("*.tar.gz") if p.stat().st_size > 0),  # not a cut-off leftover
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

    if note := parts_notice(backup_dir):
        console.print(note)
    if not archives:
        console.print("[yellow]No backups found.[/yellow]")
        return

    console.print(f"[bold]Local backups ({len(archives)}):[/bold]")
    for archive in archives:
        size_mb = archive.stat().st_size / (1024 * 1024)
        mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(archive.stat().st_mtime))
        console.print(f"  {archive.name} — {size_mb:.1f} MB ({mtime})")


# ---------------------------------------------------------------------------
# backup restore
# ---------------------------------------------------------------------------


@backup_group.command("restore")
@click.argument("file", type=click.Path(exists=True))
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
@click.pass_context
def backup_restore(ctx: click.Context, file: str, yes: bool) -> None:
    """Restore project data from a local backup archive.

    FILE is the path to a .tar.gz backup archive.  Current project data
    will be overwritten.  A safety backup is created before restoring.

    Examples:
      dango backup restore ./backup-20260224-143000.tar.gz
      dango backup restore ./backup-20260224-143000.tar.gz --yes
    """
    project_root = require_project_context(ctx)
    archive_path = Path(file).resolve()

    # Not a .tar.gz, or a project in the home folder (its dlt state is other tools' too)
    if (refusal := refusal_before_restore(project_root, archive_path)) is not None:
        console.print(f"[red]Error:[/red] {escape(refusal)}", soft_wrap=True)
        raise click.Abort()

    # Links and special files are never restored: refuse before changing anything.
    try:
        unsafe = unsafe_tar_members(archive_path)
    except (OSError, tarfile.TarError, *DAMAGED_ARCHIVE_ERRORS) as exc:
        console.print(
            f"[red]Error:[/red] Cannot read backup archive: {escape(archive_error_text(exc))}"
        )
        raise click.Abort() from exc
    if unsafe:
        console.print(
            "[red]Error:[/red] Archive contains links or special files, which a restore "
            f"never writes: {', '.join(unsafe)}. Nothing was restored."
        )
        raise click.Abort()

    # Never overwrite files a running Dango (web server, sync, dbt) has open.
    from dango.cli.helpers.process_manager import is_project_server_running

    stop_first = (
        "Stop Dango first (`dango stop`), then run the restore again. Nothing was restored."
    )
    if is_project_server_running(project_root):
        console.print(f"[red]Error:[/red] Dango is running for this project. {escape(stop_first)}")
        raise click.Abort()

    from dango.exceptions import DbtLockError
    from dango.ingestion.source_lock import every_source_sync_lock
    from dango.utils.dbt_lock import dbt_lock

    # A sync holds its source's lock while it fetches, long before it takes the dbt lock. Taken
    # first, so that a refused restore never gets in the way of a running sync's load.
    with every_source_sync_lock(project_root) as busy:
        if busy is not None:
            console.print(f"[red]Error:[/red] {escape(busy)}")
            raise click.Abort()
        try:
            with dbt_lock(project_root, source="cli", operation="restore", timeout=5):
                _restore_locked(project_root, archive_path, yes)
        except DbtLockError as exc:
            console.print(
                "[red]Error:[/red] A sync or dbt run is in progress for this project. "
                f"{escape(stop_first)}"
            )
            raise click.Abort() from exc


def _restore_locked(project_root: Path, archive_path: Path, yes: bool) -> None:
    """Confirm, take a safety backup and extract *archive_path* (caller holds the locks)."""
    if not yes:
        if not safe_confirm(
            f"This will restore project data from '{archive_path.name}'. "
            "Current data will be overwritten. Continue?"
        ):
            console.print("[yellow]Restore cancelled.[/yellow]")
            return

    # Create safety backup
    console.print("Creating safety backup...")
    safety_path = _create_safety_backup(project_root)

    if safety_path is None and not yes:
        console.print(
            "[yellow]Safety backup could not be created.[/yellow] "
            "It is recommended to manually back up your data before proceeding."
        )
        if not safe_confirm("Continue without safety backup?"):
            console.print("[yellow]Restore cancelled.[/yellow]")
            return
    elif safety_path is None:
        console.print("[yellow]Warning:[/yellow] Safety backup skipped, continuing without it.")
    else:
        console.print(f"[green]Safety backup created:[/green] {safety_path.name}")

    # Extract archive
    console.print(f"Restoring from {archive_path.name}...")
    try:
        # Without a safety backup, a live WAL may hold the only copy of recent writes.
        keep = "" if safety_path else f".pre-restore-{time.strftime('%Y%m%d-%H%M%S')}"
        skipped = _extract_archive(archive_path, project_root, keep_wal_suffix=keep)
    except (OSError, tarfile.TarError, *DAMAGED_ARCHIVE_ERRORS) as exc:
        console.print(f"[red]Error:[/red] Restore failed: {escape(archive_error_text(exc))}")
        if safety_path and safety_path.exists():
            # A Windows path cannot contain '"', so double quotes are always enough there.
            quoted = f'"{safety_path}"' if os.name == "nt" else shlex.quote(str(safety_path))
            console.print(
                f"[yellow]You can recover from the safety backup: "
                f"dango backup restore {escape(quoted)} --yes[/yellow]"
            )
        raise click.Abort() from exc

    if skipped:
        console.print(
            "[red]Restore incomplete:[/red] these files were not restored because their "
            "destination is outside the project (for example a symlink pointing elsewhere) "
            "or their name is not allowed (it contains '..', or this system cannot use it):"
        )
        for rel_path in skipped:
            console.print(f"  {escape(rel_path)}")
        if safety_path and safety_path.exists():
            console.print(f"  Safety backup: {safety_path.name}")
        raise click.Abort()

    console.print("[green]Restore complete.[/green]")
    if safety_path and safety_path.exists():
        console.print(f"  Safety backup: {safety_path.name}")
