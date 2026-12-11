"""dango/web/source_file_guard.py

Decides whether a file may be deleted through a file source (CSV / local files).

Only the source's own input files qualify: right format, matching the source's file pattern, and
never the warehouse, its sidecar files or application state.

A link is never deleted through: removing a link (symlink) removes the link, never the file it
points to, and a path that reaches its file through a linked folder (symlink or Windows junction)
inside the source folder is refused, because removing it would remove the real file under another
name. The real file stays deletable by its own path.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

from dango.utils import link_safe_read

_DATABASE_SUFFIXES: frozenset[str] = frozenset({".duckdb", ".wal", ".db", ".sqlite"})


@dataclass(frozen=True)
class DeletableFile:
    """What one delete removes.

    ``path`` is the directory entry to remove: the requested path itself, never a link's target.
    ``name_shared`` is True when another file of the source on disk has the same file name
    (for a real file, its own links do not count): rows are tracked by file name, so rows of
    that name are not known to be this file's unless the loader tracked them at this path.
    """

    path: Path
    name_shared: bool


def _refuse(detail: str) -> HTTPException:
    return HTTPException(status_code=403, detail=detail)


def _relative_to_source(
    file_path: Path, source_dir: Path, listed_dir: Path | None
) -> tuple[Path, Path]:
    """The source folder as the request writes it, and the requested path below it (no link
    followed)."""
    if ".." in file_path.parts:
        raise _refuse("A path with '..' cannot be deleted; use the path the file list shows")
    requested = Path(os.path.abspath(file_path))
    bases = [source_dir]
    if listed_dir is not None and Path(listed_dir).resolve() == source_dir:
        bases.insert(0, Path(os.path.abspath(listed_dir)))
    for base in bases:
        try:
            return base, requested.relative_to(base)
        except ValueError:
            continue
    raise _refuse(
        "This path reaches the source folder through a link; delete the file by the path "
        "the file list shows"
    )


def _linked_folder(source_root: Path, relative: Path) -> str | None:
    """The first folder of *relative* below the source folder that is a link or junction."""
    current = source_root
    for part in relative.parts[:-1]:
        current = current / part
        try:
            info = os.lstat(current)
        except OSError:
            raise HTTPException(status_code=404, detail="File not found") from None
        if link_safe_read.is_link(info):
            return part
    return None


def _refuse_linked_folder(part: str, real_is_listed: bool) -> HTTPException:
    if real_is_listed:
        return _refuse(
            f"This path goes through the linked folder '{part}', so deleting it would delete "
            "the real file it points to. Delete the real file by its own path, or remove "
            "the folder link on disk."
        )
    return _refuse(
        f"This file is reached only through the linked folder '{part}', so it cannot be "
        "deleted here: that would delete the real file the link points to. Remove it on disk "
        "by deleting the folder link, or change the source's file pattern."
    )


def check_deletable_source_file(
    file_path: Path,
    *,
    source_dir: Path,
    file_pattern: str,
    project_root: Path,
    warehouse_path: Path,
    listed_dir: Path | None = None,
) -> DeletableFile:
    """Return what deleting *file_path* removes if it may be deleted, else raise HTTP 403.

    ``source_dir`` and ``warehouse_path`` must already be resolved. ``listed_dir`` is the source
    folder as configured (before links are resolved), the form the file list shows paths in.
    """
    source_root, relative = _relative_to_source(file_path, source_dir, listed_dir)
    # a path through a linked folder is refused below (after the listing, for the message)
    linked_part = _linked_folder(source_root, relative)
    entry = source_root / relative

    resolved = entry.resolve()
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    entry_is_link = link_safe_read.is_link(os.lstat(entry))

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
    matched = {Path(match) for match in [*listing.files, *listing.kept, *listing.duplicates]}
    if linked_part is not None:
        real_entry = Path(os.path.realpath(entry.parent)) / entry.name
        raise _refuse_linked_folder(linked_part, real_entry in matched)
    # The entry itself must be listed (a link by its own path), not only the file it points to
    if source_dir / relative not in matched:
        raise _refuse("This file is not one the source loads (directory and file pattern)")

    this = source_dir / relative
    here = os.path.realpath(this)
    name_shared = any(
        m.name == entry.name and m != this and (entry_is_link or os.path.realpath(m) != here)
        for m in matched
    )
    return DeletableFile(path=entry, name_shared=name_shared)


def _location(path: str | Path) -> str:
    """The directory entry *path* names: its folder with links resolved, plus its own name."""
    absolute = os.path.abspath(path)
    folder = os.path.realpath(os.path.dirname(absolute))
    return os.path.normcase(os.path.join(folder, os.path.basename(absolute)))


def rows_belong_to_file(records: list[tuple[str, str | None]], deletable: DeletableFile) -> bool:
    """True if the rows named like *deletable* may be deleted with it.

    ``records`` are the source's ``(file_path, status)`` rows of ``_dango_file_metadata``.
    Rows are deleted by file name, so they go only when the loader tracked this name at this
    path, or nothing tracks the name and no other file on disk has it. When another tracked
    file has the name, the rows are that file's and stay. The loader's rule
    (``file_records.may_delete_rows``), with a record matched by the entry it names.
    """
    from dango.ingestion.file_records import may_delete_rows

    here = _location(deletable.path)
    return may_delete_rows(
        records,
        deletable.path.name,
        lambda file_path: _location(file_path) == here,
        untracked_ok=not deletable.name_shared,
    )


def records_of_file(records: list[tuple[str, str | None]], deletable: DeletableFile) -> list[str]:
    """The recorded paths in *records* that name the same directory entry as *deletable*."""
    here = _location(deletable.path)
    return [file_path for file_path, _status in records if _location(file_path) == here]
