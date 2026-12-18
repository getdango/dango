"""dango/ingestion/sources/kept_data.py

What the warehouse still holds of a source being removed, and what `dango db clean` does with it.

Read-only. "Can remove" is exactly what the orphan scan `dango db clean` uses returns for the
configuration without the source. Local code that runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from dango.config.source_datasets import schemas_of
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["PREFIX", "kept_data_warnings", "owned_staging"]

PREFIX = "Warehouse: "
_SHOWN = 10


def owned_staging(stem: str, name: str, other_names: list[str]) -> bool:
    """True if staging model/table `stem` belongs to source `name` (not a `name__x` source)."""
    if not stem.startswith(f"stg_{name}__"):
        return False
    return not any(stem.startswith(f"stg_{o}__") for o in other_names if o.startswith(f"{name}__"))


def _listed(tables: list[tuple[str, str]]) -> str:
    names = sorted(f"{schema}.{table}" for schema, table in tables)
    more = f" and {len(names) - _SHOWN} more" if len(names) > _SHOWN else ""
    return ", ".join(names[:_SHOWN]) + more


def _tables_of_source(
    path: Path, source: Any, other_names: list[str]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(every table in the source's own schemas, its dbt staging tables)."""
    import duckdb

    schemas = set(schemas_of(source))
    conn = duckdb.connect(str(path), read_only=True)
    try:
        rows = conn.execute(
            "SELECT table_schema, table_name FROM information_schema.tables"
        ).fetchall()
    finally:
        conn.close()
    raw = [(s, t) for s, t in rows if s.lower() in schemas]
    staging = [
        (s, t) for s, t in rows if s == "staging" and owned_staging(t, source.name, other_names)
    ]
    return raw, staging


def kept_data_warnings(
    project_root: Path, config: Any, source: Any, others: list[Any]
) -> list[str]:
    """Lines (each starting with `PREFIX`) saying what stays after *source* is removed.

    *others* are the sources that remain. Never raises: a warehouse that cannot be read is said so.
    """
    name = source.name
    nothing = (
        f"{PREFIX}no data tables of '{name}' were found, so there is nothing for `dango db clean` "
        "to remove."
    )
    path = project_root / "data" / "warehouse.duckdb"
    if not path.exists():
        return [nothing]
    try:
        from dango.utils.orphan_scan import scan_orphans

        found, staging = _tables_of_source(path, source, [other.name for other in others])
        if not found and not staging:
            return [nothing]
        remaining = config.sources.model_copy(update={"sources": others})
        scan = scan_orphans(path, config.model_copy(update={"sources": remaining}))
    except Exception as exc:
        logger.debug("removed_source_tables_not_listed", error_type=type(exc).__name__)
        return [
            f"{PREFIX}data/warehouse.duckdb could not be read (it may be in use), so the tables "
            f"of '{name}' are not listed. This command did not delete any of them; its raw "
            f"schema is {schemas_of(source)[0]}. `dango db clean` lists what it can remove and "
            "asks before it drops anything."
        ]

    droppable = {(schema, table) for schema, table, _size in scan.orphans}
    raw = [(schema, table) for schema, table in found if not table.startswith("_dlt_")]
    if not raw and not staging:
        left = sorted({schema for schema, table in found if (schema, table) in droppable})
        if not left:
            return [nothing]
        return [
            f"{PREFIX}no data tables of '{name}' were found; `dango db clean` can remove the "
            f"bookkeeping tables left in {', '.join(left)}."
        ]
    lines = []
    can = [row for row in raw if row in droppable]
    if can:
        lines.append(
            f"{PREFIX}`dango db clean` can remove these tables (it lists them and asks first): "
            f"{_listed(can)}"
        )
    stays = staging
    shared: dict[tuple[str, ...], list[tuple[str, str]]] = {}
    for row in raw:
        if row in droppable:
            continue
        sharers = tuple(o.name for o in others if row[0].lower() in schemas_of(o))
        if sharers:
            shared.setdefault(sharers, []).append(row)
        else:
            stays = [*stays, row]
    if stays:
        # The sync position stays while the source's own tables do: dropped by hand, it would
        # still be applied to a source added again under the same name.
        again = (
            f". If you drop them and later add '{name}' again, run `dango sync {name} "
            "--full-refresh` as its first sync (Dango still remembers what it already loaded)."
        )
        lines.append(
            f"{PREFIX}`dango db clean` does not remove these, they stay until you drop them with "
            f"a DuckDB client: {_listed(stays)}{again if len(stays) > len(staging) else ''}"
        )
    for sharers, tables in sorted(shared.items()):
        who = " and ".join(f"source '{other}'" for other in sharers)
        loads = "also loads" if len(sharers) == 1 else "also load"
        refresh = " or ".join(f"`dango sync {other} --full-refresh`" for other in sharers)
        lines.append(
            f"{PREFIX}{who} {loads} into this dataset, so Dango cannot tell whose rows these "
            f"tables hold: {_listed(tables)}. `dango db clean` keeps them. While the saved state of "
            f"'{name}' stays in this project (it is kept while these tables are there), {refresh} "
            f"and a sync that replaces a table are refused for the tables '{name}' loaded rows "
            "into; any other table there can still be dropped or emptied."
        )
    return lines
