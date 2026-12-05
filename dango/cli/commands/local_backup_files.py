"""dango/cli/commands/local_backup_files.py

Helpers for the local ``dango backup`` commands: which archive members a restore writes, where they land, what it does to dlt state, and how a safety backup adds a directory tree.
"""

from __future__ import annotations

import os
import tarfile
from pathlib import Path

from rich.markup import escape

from dango.cli import console
from dango.platform.cloud.backup import (
    BACKUP_DIRS,
    BACKUP_FILES,
    DATABASE_FILES,
    METABASE_CONFIG_FILE,
    wal_sidecar_names,
)
from dango.platform.cloud.backup_restore import is_backup_excluded
from dango.platform.cloud.restore_pipeline_state import (
    DUPLICATE_ROWS_WARNING,
    pipeline_names,
    set_aside_pipeline_state,
)

SRV_PREFIX = "/srv/dango/project/"


def add_tree(tf: tarfile.TarFile, root: Path, arcname: str) -> None:
    """Add regular files and directories below *root* as *arcname*/…, never following links.

    ``BACKUP_EXCLUDES`` names are left out; links and special files are left out with a
    warning (a restore refuses archives that contain them).
    """
    tf.add(str(root), arcname=arcname, recursive=False)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        prefix = arcname if rel_dir == "." else f"{arcname}/{rel_dir}"
        kept_dirs = []
        for name in sorted(dirnames):
            path = Path(dirpath) / name
            if is_backup_excluded(name):
                continue
            if path.is_symlink():
                console.print(
                    f"[yellow]Warning:[/yellow] Not in safety backup (link): {escape(f'{prefix}/{name}')}"
                )
                continue
            tf.add(str(path), arcname=f"{prefix}/{name}", recursive=False)
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if is_backup_excluded(name):
                continue
            if path.is_symlink() or not path.is_file():
                console.print(
                    "[yellow]Warning:[/yellow] Not in safety backup (link or special file): "
                    f"{escape(f'{prefix}/{name}')}"
                )
                continue
            tf.add(str(path), arcname=f"{prefix}/{name}", recursive=False)


def clear_sidecar(sidecar: Path, keep_suffix: str) -> None:
    """Delete a live WAL sidecar, or rename it with *keep_suffix* when one is given."""
    if not keep_suffix:
        sidecar.unlink(missing_ok=True)
    elif sidecar.exists():
        kept = sidecar.with_name(sidecar.name + keep_suffix)
        sidecar.replace(kept)
        console.print(f"[yellow]Warning:[/yellow] Live database WAL kept as {kept}")


def reset_state_for_restored_warehouse(
    project_root: Path, live_pipelines: list[str], on_server: bool
) -> Exception | None:
    """After the warehouse was replaced: move the dlt state aside and warn about duplicates.

    Also runs while a restore is failing or was interrupted, so it does not raise: each
    pipeline is moved on its own, every failure is printed, and the first one is returned
    for the caller to raise when nothing else failed.
    """
    try:
        restored = pipeline_names(project_root)
    except Exception:  # an unexpected load error must not leave the state in place
        restored = None
    if restored is None:
        console.print(
            "[yellow]Warning:[/yellow] The restored sources.yml could not be loaded; "
            "resetting dlt state for the sources the project had before the restore."
        )
    extra_root = project_root / ".dlt" / "pipelines" if on_server else None
    moved: list[Path] = []
    failed: list[tuple[str, Exception]] = []
    for name in sorted(set(live_pipelines + (restored or []))):
        try:
            moved += set_aside_pipeline_state([name], extra_root)
        except Exception as exc:
            failed.append((name, exc))
    for kept in moved:
        console.print(
            f"[yellow]Note:[/yellow] Live dlt pipeline state moved to {escape(str(kept))}"
        )
    for name, error in failed:
        console.print(
            f"[red]Error:[/red] Could not move the dlt state of pipeline {escape(name)} aside: "
            f"{escape(str(error))}. Rename its directory under .dlt/pipelines before the next "
            "sync, or rows loaded since the backup may be missed."
        )
    console.print(f"[yellow]Warning:[/yellow] {DUPLICATE_ROWS_WARNING}")
    return failed[0][1] if failed else None


def member_rel_path(name: str) -> str:
    """Map an archive member name to a path relative to the project root."""
    if name.startswith(SRV_PREFIX):
        return name[len(SRV_PREFIX) :]
    if name.startswith("backup-") and "/" in name:
        # Legacy path: backup-TIMESTAMP/project/...
        return name.split("/", 1)[1]
    return name


DB_SIDECARS = frozenset(side for db in DATABASE_FILES for side in wal_sidecar_names(db))


def is_backup_member(rel_path: str) -> bool:
    """True if *rel_path* is something a Dango backup contains (secrets never are)."""
    if rel_path in ("manifest.json", METABASE_CONFIG_FILE) or rel_path in BACKUP_FILES:
        return True
    if rel_path in DB_SIDECARS:  # carried by a safety backup when a checkpoint failed
        return True
    return any(rel_path.startswith(d + "/") for d in BACKUP_DIRS)
