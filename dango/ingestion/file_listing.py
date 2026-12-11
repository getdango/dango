"""dango/ingestion/file_listing.py

Which files a csv / local_files source picks up: the pattern match plus what is left out and why.

Left out: a folder named like a file, Excel lock files (`~$name.csv`), a broken or looping symlink,
and a path that is the same real file as another match (a symlink beside its target). Level 1
helper, no DuckDB; local code, runs on Windows, macOS and Linux. Matching follows the platform:
`*.csv` does not match `A.CSV` on macOS/Linux. A pattern with `**` is walked here (links to folders
are followed, a link back to a folder being walked is not), because Python's glob loops on them.
"""

from __future__ import annotations

import fnmatch
import glob
import os
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

LOCK_FILE_PREFIX = "~$"


@dataclass
class FileListing:
    """The files of one source folder.

    ``files`` are the paths to load (sorted). ``kept`` are paths left out whose earlier rows must
    stay (lock file, broken link): they are never treated as deleted. ``failed`` maps the kept
    paths that are not lock files to a reason, so the sync names them. ``duplicates`` maps a path
    left out because it is the same real file as another match to the path kept. ``notes`` are
    one-line messages for the console.
    """

    files: list[str] = field(default_factory=list)
    kept: set[str] = field(default_factory=set)
    failed: dict[str, str] = field(default_factory=dict)
    duplicates: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def is_lock_file_name(name: str) -> bool:
    """True for the owner file Excel leaves beside an open workbook (`~$name.csv`)."""
    return name.startswith(LOCK_FILE_PREFIX)


def _components(pattern: str) -> list[str]:
    text = pattern.replace("\\", "/") if os.sep == "\\" else pattern
    return [c for c in text.split("/") if c not in ("", ".")]


def _names_matching(folder: str, comp: str) -> list[str]:
    """The entries of *folder* a one-level pattern matches (hidden ones only for a dot pattern)."""
    if not glob.has_magic(comp):
        return [comp] if os.path.lexists(os.path.join(folder, comp)) else []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    if not comp.startswith("."):
        names = [n for n in names if not n.startswith(".")]
    return sorted(fnmatch.filter(names, comp))


def _name_fits(name: str, comp: str) -> bool:
    """True if one path part is matched by a one-level pattern (what ``_names_matching`` picks)."""
    if not glob.has_magic(comp):
        return os.path.normcase(name) == os.path.normcase(comp)
    if name.startswith(".") and not comp.startswith("."):
        return False
    return fnmatch.fnmatch(name, comp)


def _fits(parts: Sequence[str], comps: list[str]) -> bool:
    if not comps:
        return not parts
    if comps[0] == "**":  # any number of folders, none included; the last part is the file
        if _fits(parts, comps[1:]):
            return True
        return len(parts) > 1 and not parts[0].startswith(".") and _fits(parts[1:], comps)
    return bool(parts) and _name_fits(parts[0], comps[0]) and _fits(parts[1:], comps[1:])


def is_name_pattern(pattern: str) -> bool:
    """True for a pattern that is only a file name (``*.csv``): no folder part, no ``**``."""
    return len(_components(pattern)) <= 1 and "**" not in pattern


def matches_pattern(parts: Sequence[str], pattern: str) -> bool:
    """True if the file at *parts* (its path below the source folder) is matched by *pattern*.

    The same reading of the pattern as ``list_source_files``, decided from the path alone: the
    pattern is read from the source folder, ``**`` is any number of folders (none included) and
    a hidden folder is never walked.
    """
    comps = _components(pattern)
    if comps and comps[-1] == "**":
        comps.append("*")
    return _fits(parts, comps)


def _walk(
    folder: str, comps: list[str], ancestors: frozenset[str], walked: set[tuple[str, int]]
) -> Iterator[str]:
    """Paths under *folder* matching *comps*; ``**`` is any number of folders (none included).

    A link to a folder is not walked when its real folder was already walked for the same part of
    the pattern: a chain with two links per level has 2**n routes and would never finish.
    """
    if not comps:
        return
    comp, rest = comps[0], comps[1:]
    if comp == "**":
        yield from _walk(folder, rest, ancestors, walked)
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return
        for name in names:
            path = os.path.join(folder, name)
            real = os.path.realpath(path)
            if name.startswith(".") or not os.path.isdir(path) or real in ancestors:
                continue
            if os.path.islink(path) and (real, len(comps)) in walked:
                continue
            walked.add((real, len(comps)))
            yield from _walk(path, comps, ancestors | {real}, walked)
        return
    for name in _names_matching(folder, comp):
        path = os.path.join(folder, name)
        if not rest:
            yield path
        elif os.path.isdir(path):
            yield from _walk(path, rest, ancestors | {os.path.realpath(path)}, walked)


def _match(directory: Path, pattern: str) -> list[str]:
    if "**" not in pattern or os.path.isabs(pattern):
        return sorted(glob.glob(os.path.join(glob.escape(str(directory)), pattern)))
    start = str(directory)
    comps = _components(pattern)
    if comps and comps[-1] == "**":
        comps.append("*")
    return sorted(set(_walk(start, comps, frozenset({os.path.realpath(start)}), set())))


def _through_link(path: str, directory: Path) -> bool:
    """True if *path* reaches its file through a link to a folder below *directory*."""
    try:
        logical = os.path.relpath(path, directory)
        actual = os.path.relpath(os.path.realpath(path), os.path.realpath(directory))
    except ValueError:  # Windows: the file is on another drive than the folder, so it is a link
        return True
    return logical != actual


def list_source_files(directory: Path, pattern: str, supported: Collection[str]) -> FileListing:
    """Match *pattern* in *directory* (``**`` reaches every level) and drop what cannot be data."""
    listing = FileListing()
    usable: list[str] = []
    for path in _match(directory, pattern):
        name = os.path.basename(path)
        ext = Path(path).suffix.lower()
        if ext not in supported:
            if ext:  # no extension: a folder
                listing.notes.append(f"Skipping unsupported format: {name}")
            continue
        if is_lock_file_name(name):
            listing.kept.add(path)
            listing.notes.append(f"Skipping {name} (a lock file left by Excel)")
        elif os.path.isfile(path):
            usable.append(path)
        elif os.path.islink(path) and not os.path.isdir(path):
            reason = "a link to a file that cannot be reached"
            listing.kept.add(path)
            listing.failed[path] = reason
            listing.notes.append(f"Skipping {name} ({reason})")
        # a folder (or an entry that vanished) is not a file

    groups: dict[str, list[str]] = {}
    for path in usable:
        groups.setdefault(os.path.realpath(path), []).append(path)
    for paths in groups.values():
        # keep the real file over a link to it (or a path through a folder link), else the first
        keeper = min(paths, key=lambda p: (os.path.islink(p), _through_link(p, directory)))
        for path in paths:
            if path != keeper:
                listing.duplicates[path] = keeper
                listing.notes.append(
                    f"Skipping {os.path.basename(path)} (the same file as {os.path.basename(keeper)})"
                )
    listing.files = [p for p in usable if p not in listing.duplicates]
    return listing
