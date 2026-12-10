"""dango/web/source_file_guard.py

Decides whether a file may be deleted through a file source (CSV / local files).

Only the source's own input files qualify: right format, matching the source's file pattern, and
never the warehouse, its sidecar files or application state.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException

_DATABASE_SUFFIXES: frozenset[str] = frozenset({".duckdb", ".wal", ".db", ".sqlite"})


def _refuse(detail: str) -> HTTPException:
    return HTTPException(status_code=403, detail=detail)


def check_deletable_source_file(
    file_path: Path,
    *,
    source_dir: Path,
    file_pattern: str,
    project_root: Path,
    warehouse_path: Path,
) -> Path:
    """Return the resolved path of *file_path* if it may be deleted, else raise HTTP 403.

    ``source_dir`` and ``warehouse_path`` must already be resolved.
    """
    resolved = file_path.resolve()
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    warehouse_name = warehouse_path.name
    if (
        resolved == warehouse_path
        or resolved.name == warehouse_name
        or resolved.name.startswith(f"{warehouse_name}.")
        or resolved.suffix.lower() in _DATABASE_SUFFIXES
    ):
        raise _refuse("The warehouse database cannot be deleted through a source")

    state_dir = (project_root / ".dango").resolve()
    if resolved == state_dir or state_dir in resolved.parents:
        raise _refuse("Application state files cannot be deleted through a source")

    # What the loader matches (its own listing, so ``**`` and glob characters in the folder name
    # behave the same), in a format it can read; files it leaves out are still the source's files.
    from dango.ingestion.csv_loader import SUPPORTED_READ_FUNCTIONS
    from dango.ingestion.file_listing import list_source_files

    if resolved.suffix.lower() not in SUPPORTED_READ_FUNCTIONS:
        raise _refuse("This file type is not an input file of the source")
    listing = list_source_files(source_dir, file_pattern, SUPPORTED_READ_FUNCTIONS)
    matched = [*listing.files, *listing.kept, *listing.duplicates]
    loaded = {Path(match).resolve() for match in matched}
    if resolved not in loaded:
        raise _refuse("This file is not one the source loads (directory and file pattern)")

    return resolved
