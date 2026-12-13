"""dango/utils/paths.py

Containment check for a path that may not exist yet (a source directory before it is created).
"""

from __future__ import annotations

import os
from pathlib import Path


def is_inside(root: Path, candidate: Path | str) -> bool:
    """True when *candidate* (absolute, or relative to *root*) is *root* or lies under it.

    The deepest part of the path that exists is resolved strictly, so links and junctions in it
    are followed. The parts that do not exist yet are added as written, and a ``..`` among them
    is refused, since it cannot be resolved without the folders it climbs out of. A part that
    exists but cannot be resolved (a dangling link, a loop, no access) is refused too, never
    taken as missing.

    It never calls a non-strict ``resolve()``: on Windows that can return the path with its
    ``\\\\?\\`` prefix when another thread or process creates a missing folder of it meanwhile
    (CPython strips the prefix only when both of its lookups fail the same way), which made a
    valid folder look outside the project.
    """
    try:
        base = Path(root).resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    existing = Path(root) / candidate
    missing: list[str] = []
    while not os.path.lexists(existing):
        if existing.parent == existing:
            return False
        missing.append(existing.name)
        existing = existing.parent
    if ".." in missing:
        return False
    try:
        resolved = existing.resolve(strict=True)
    except (OSError, RuntimeError):  # RuntimeError: a link loop, before Python 3.13
        return False
    return resolved.joinpath(*reversed(missing)).is_relative_to(base)
