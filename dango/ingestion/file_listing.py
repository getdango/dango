"""dango/ingestion/file_listing.py

Which files a csv / local_files source picks up: the pattern match plus what is left out and why.

Left out: a folder named like a file, Excel lock files (`~$name.csv`), a text-format file with NUL
bytes (not text), a broken or looping symlink, and a path that is the same real file as another
match (a symlink beside its target). Level 1 helper, no DuckDB; local code, runs on Windows,
macOS and Linux. Matching follows the platform: `*.csv` does not match `A.CSV` on macOS/Linux.
"""

from __future__ import annotations

import glob
import os
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

LOCK_FILE_PREFIX = "~$"
_TEXT_EXTENSIONS = frozenset({".csv", ".json", ".jsonl", ".ndjson"})
_SNIFF_BYTES = 8192
_UTF_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\xef\xbb\xbf")


@dataclass
class FileListing:
    """The files of one source folder.

    ``files`` are the paths to load (sorted). ``kept`` are paths left out whose earlier rows must
    stay (lock file, binary file, broken link): they are never treated as deleted. ``duplicates``
    maps a path left out because it is the same real file as another match to the path kept.
    ``notes`` are one-line messages for the console.
    """

    files: list[str] = field(default_factory=list)
    kept: set[str] = field(default_factory=set)
    duplicates: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def is_lock_file_name(name: str) -> bool:
    """True for the owner file Excel leaves beside an open workbook (`~$name.csv`)."""
    return name.startswith(LOCK_FILE_PREFIX)


def _looks_binary(path: str) -> bool:
    """True if a text-format file starts with NUL bytes that are not UTF-16/32 text."""
    try:
        with open(path, "rb") as handle:
            chunk = handle.read(_SNIFF_BYTES)
    except OSError:
        return False  # let the load report the real reason
    if b"\x00" not in chunk or chunk.startswith(_UTF_BOMS):
        return False
    half = max(len(chunk) // 2, 1)
    # UTF-16 without a mark: one byte of every pair is mostly NUL
    return max(chunk[0::2].count(0), chunk[1::2].count(0)) < 0.4 * half


def list_source_files(directory: Path, pattern: str, supported: Collection[str]) -> FileListing:
    """Match *pattern* in *directory* (``**`` reaches every level) and drop what cannot be data."""
    listing = FileListing()
    matches = sorted(glob.glob(os.path.join(glob.escape(str(directory)), pattern), recursive=True))
    usable: list[str] = []
    for path in matches:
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
            if ext in _TEXT_EXTENSIONS and _looks_binary(path):
                listing.kept.add(path)
                listing.notes.append(f"Skipping {name} (not a text file: it contains NUL bytes)")
            else:
                usable.append(path)
        elif os.path.islink(path) and not os.path.isdir(path):
            listing.kept.add(path)
            listing.notes.append(f"Skipping {name} (a link to a file that cannot be reached)")
        # a folder (or an entry that vanished) is not a file

    groups: dict[str, list[str]] = {}
    for path in usable:
        groups.setdefault(os.path.realpath(path), []).append(path)
    for paths in groups.values():
        # keep the real file over a link to it, else the first by name
        keeper = next((p for p in paths if not os.path.islink(p)), paths[0])
        for path in paths:
            if path != keeper:
                listing.duplicates[path] = keeper
                listing.notes.append(
                    f"Skipping {os.path.basename(path)} (the same file as {os.path.basename(keeper)})"
                )
    listing.files = [p for p in usable if p not in listing.duplicates]
    return listing
