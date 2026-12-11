"""dango/config/dropped_keys.py

Which settings of a config file a Dango save would drop because Dango's models do not know them.

`project.yml` and `sources.yml` are rewritten from Dango's models (the setup wizard, `source add`,
`remove`, `enable`, rename). A key the models do not know (a typo, a note, a setting of a newer
Dango) is not in the new text. `ConfigLoader` passes the keys found here to the comment copy
(`comment_backup.keep_comment_copy`), which saves the file first. A key Dango knows and removes on
purpose (a removed source, an unset option) is not listed. Pure functions; Windows, macOS, Linux.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

__all__ = ["dropped_unknown_keys", "key_paths", "unknown_keys_dropped_from"]


def _item_label(item: Any, index: int) -> str:
    """A list item is named by its `name` (sources move when one is removed), else by position."""
    if isinstance(item, dict) and isinstance(item.get("name"), str):
        return f"[{item['name']}]"
    return f"[{index}]"


def key_paths(data: Any, prefix: str = "") -> set[str]:
    """Every mapping key in *data*, as a dotted path (`sources[orders].local_files.directory`)."""
    found: set[str] = set()
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            found.add(path)
            found |= key_paths(value, path)
    elif isinstance(data, list):
        for index, item in enumerate(data):
            found |= key_paths(item, prefix + _item_label(item, index))
    return found


def dropped_unknown_keys(old: Any, known: Any, new: Any) -> list[str]:
    """Paths in *old* that *known* (old as Dango's models read it) lacks and *new* lacks too.

    A key inside a dropped key is not listed separately.
    """
    gone = (key_paths(old) - key_paths(known)) - key_paths(new)
    return sorted(
        path
        for path in gone
        if not any(path.startswith((f"{other}.", f"{other}[")) for other in gone)
    )


def unknown_keys_dropped_from(
    path: Path, read_known: Callable[[dict[str, Any]], dict[str, Any]], new: dict[str, Any]
) -> list[str]:
    """The keys of the file at *path* that saving *new* drops and *read_known* does not keep.

    *read_known* maps the file's data to what Dango's models make of it (raise if it cannot: then
    every key that *new* lacks counts). Empty when the file is missing or is not a YAML mapping.
    """
    try:
        old = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, yaml.YAMLError):
        return []
    if not isinstance(old, dict):
        return []
    try:
        known = read_known(old)
    except Exception:
        known = {}
    return dropped_unknown_keys(old, known, new)
