"""dango/cli/commands/local_backup_partials.py

The unfinished copy a restore writes before it changes anything, the errors of a cut-off
archive, and the refusals before a restore starts. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import os
import re
import zlib
from pathlib import Path

import psutil

# A cut-off .tar.gz raises EOFError (or zlib.error when damaged), not a TarError
DAMAGED_ARCHIVE_ERRORS = (EOFError, zlib.error)

# The safety copy is written as `<name>.tar.gz.<pid>.part` and renamed to `<name>.tar.gz` when
# complete. The process id says whether the process that was writing it is still there.
_PART = re.compile(r"pre-restore-\d{8}-\d{6}-[a-z0-9_]{8}\.tar\.gz\.(\d+)\.part")


def refusal_before_restore(project_root: Path, archive_path: Path) -> str | None:
    """Why ``dango backup restore`` stops before it changes anything (None: it may go on).

    The archive is not a ``.tar.gz``, or the project's ``.dlt`` is dlt's machine-wide folder (a
    project made in the home folder): moving its dlt state aside would move other tools' folders.
    """
    from dango.ingestion.shared_dlt_folder import machine_folder_refusal

    if not archive_path.name.endswith(".tar.gz"):
        return "Backup file must be a .tar.gz archive."
    shared = machine_folder_refusal(project_root)
    return None if shared is None else f"Nothing was restored. {shared}"


def archive_error_text(exc: BaseException) -> str:
    """The message for an archive that could not be read."""
    if isinstance(exc, DAMAGED_ARCHIVE_ERRORS):
        return "the archive is incomplete or damaged (was it fully copied or downloaded?)"
    return str(exc)


def part_suffix() -> str:
    """The ending of the unfinished copy this process writes."""
    return f".{os.getpid()}.part"


def finished_name(part: Path) -> Path:
    """Where the unfinished copy goes when it is complete."""
    return part.with_name(part.name.removesuffix(part_suffix()))


def stale_parts(backup_dir: Path) -> list[Path]:
    """Unfinished copies Dango named whose writing process no longer exists (never a live one's)."""
    try:
        names = [p for p in backup_dir.iterdir() if p.is_file()]
    except OSError:
        return []
    stale = []
    for path in names:
        found = _PART.fullmatch(path.name)
        if found and not psutil.pid_exists(int(found.group(1))):
            stale.append(path)
    return sorted(stale)


def parts_notice(backup_dir: Path, *, remove: bool = False) -> str | None:
    """The line to print about stale unfinished copies (deleting them first when *remove*)."""
    if remove:
        if gone := remove_stale_parts(backup_dir):
            return f"[dim]Removed {len(gone)} unfinished copy(ies) of an interrupted restore.[/dim]"
        return None
    if unfinished := stale_parts(backup_dir):
        return (
            f"[yellow]{len(unfinished)} unfinished restore copy(ies) in .dango/backups "
            "(from an interrupted restore, safe to delete; the next restore removes them).[/yellow]"
        )
    return None


def remove_stale_parts(backup_dir: Path) -> list[str]:
    """Delete the stale unfinished copies; returns the names removed."""
    removed = []
    for path in stale_parts(backup_dir):
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path.name)
    return removed
