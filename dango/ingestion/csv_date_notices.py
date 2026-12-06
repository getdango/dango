"""dango/ingestion/csv_date_notices.py

The ambiguous-date warnings the last syncs of file sources recorded, for `dango status`,
`dango validate` and the MCP `validate_source` tool.
"""

from __future__ import annotations

from pathlib import Path

from dango.utils.sync_history import load_sync_history

_HISTORY_LOOKED_AT = 20


def recent_date_warnings(project_root: Path) -> dict[str, list[str]]:
    """``{source: warnings}`` for enabled file sources that declare no date or time format.

    A source's warnings are those of its most recent sync that recorded any. Declaring a format
    clears them: the files are then read the declared way and nothing is ambiguous.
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
        if block is None or block.date_format or block.timestamp_format:
            continue
        for entry in load_sync_history(project_root, source.name, limit=_HISTORY_LOOKED_AT):
            warnings = entry.get("date_warnings")
            if isinstance(warnings, list) and warnings:
                found[source.name] = [str(w) for w in warnings]
                break
    return found
