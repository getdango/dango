"""dango/ingestion/csv_date_notices.py

The ambiguous-date warnings the last syncs of file sources recorded, for `dango status`,
`dango validate` and the MCP `validate_source` tool.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dango.utils.sync_history import load_sync_history

_HISTORY_LOOKED_AT = 100  # the history keeps this many entries
_SUMMARY_END = "more date warning(s)"


def _still_open(warnings: list[str], block: Any) -> list[str]:
    """The warnings a declared format does not already settle (a summary line only with some)."""
    declared = [
        setting
        for setting, value in (
            ("date_format", block.date_format),
            ("timestamp_format", block.timestamp_format),
        )
        if value
    ]
    kept = [w for w in warnings if not any(f"Set {setting}" in w for setting in declared)]
    lines = [w for w in kept if not w.endswith(_SUMMARY_END)]
    if not lines:
        return []
    if len(kept) < len(warnings):  # its count may include lines the setting covers
        kept = [
            f"{w.split(': and ')[0]}: and {_SUMMARY_END}" if w.endswith(_SUMMARY_END) else w
            for w in kept
        ]
    return kept


def recent_date_warnings(project_root: Path) -> dict[str, list[str]]:
    """``{source: warnings}`` for enabled file sources whose latest scanning sync had warnings.

    A source's warnings are those of its most recent sync that looked at CSV files (one that
    loaded none records nothing); a clean sync records an empty list and so clears them. Only
    warnings that a declared date or time format does not settle are listed.
    """
    from dango.config.helpers import load_config

    try:
        sources = load_config(project_root).sources.get_enabled_sources()
    except Exception:
        return {}
    found: dict[str, list[str]] = {}
    for source in sources:
        block = source.csv if source.type.value == "csv" else None
        block = source.local_files if source.type.value == "local_files" else block
        if block is None:
            continue
        for entry in load_sync_history(project_root, source.name, limit=_HISTORY_LOOKED_AT):
            warnings = entry.get("date_warnings")
            if not isinstance(warnings, list):
                continue
            open_ones = _still_open([str(w) for w in warnings], block)
            if open_ones:
                found[source.name] = open_ones
            break
    return found
