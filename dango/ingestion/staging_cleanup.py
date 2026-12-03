"""dango/ingestion/staging_cleanup.py

Which dlt staging schemas (`<dataset>_staging`) the end of a sync may drop, which sources a sync
must refuse because of them, and when a staged full refresh must not run because it would drop a
schema it did not make. A schema a configured source loads into is never dropped: a source
called `a_staging` writes `raw_a_staging`, the same name dlt uses for the merge-staging tables of
source `a`, and dlt empties same-named tables there after every sync of `a`, so `a` is not synced
while that source exists. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.source_checks import staging_collisions
from dango.config.source_datasets import claimed_schemas, schemas_of
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "staged_refresh_claim_refusal",
    "staged_refresh_content_refusal",
    "staging_collision_refusals",
    "staging_schemas_to_drop",
]

# dlt creates this table in the same transaction as the other tables of a schema it writes
_DLT_VERSION_TABLE = "_dlt_version"


def _claimed_by_configuration(project_root: Path, given: Iterable[DataSource]) -> set[str] | None:
    """Schemas the configured sources and the sources of this sync may write to (None: unknown)."""
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("staging_cleanup_config_unreadable", error_type=type(exc).__name__)
        return None
    return claimed_schemas([*configured, *given])


def staging_schemas_to_drop(
    schemas: Iterable[str],
    succeeded: Iterable[str],
    project_root: Path,
    given: Iterable[DataSource],
) -> list[str]:
    """The `*_staging` schemas of *schemas* that belong to a source that synced and that no source claims.

    A schema qualifies when its name without `_staging` (and without a `raw_` prefix) is a source that
    succeeded; it is kept when any configured source, enabled or not, or any of the sources *given*
    to this sync may write to it. When the configuration cannot be read nothing is dropped.
    """
    done = set(succeeded)
    candidates = [
        name
        for name in schemas
        if (base := name.removesuffix("_staging")) in done or base.removeprefix("raw_") in done
    ]
    if not candidates:
        return []
    claimed = _claimed_by_configuration(project_root, given)
    if claimed is None:
        return []
    kept = [name for name in candidates if name.casefold() in claimed]
    if kept:
        logger.debug("staging_schema_kept_a_source_loads_into_it", schemas=kept)
    return [name for name in candidates if name.casefold() not in claimed]


def _names(claimants: list[str]) -> str:
    quoted = ", ".join(f"'{name}'" for name in claimants)
    return f"source {quoted}" if len(claimants) == 1 else f"sources {quoted}"


def staging_collision_refusals(project_root: Path, given: Iterable[DataSource]) -> dict[str, str]:
    """Why a source of *given* must not sync, by source name (empty: every source may sync).

    A source whose dlt staging schema is claimed by another configured source (enabled or not) or by
    another source of this sync is refused: dlt writes its merge-staging tables there and empties the
    same-named tables of the claimant after every sync. The claimant itself is not refused. When the
    configuration cannot be read, only the sources of this sync are compared.
    """
    listed = list(given)
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("staging_collision_config_unreadable", error_type=type(exc).__name__)
        configured = []
    by_name = {source.name: source for source in [*configured, *listed]}
    wanted = {source.name for source in listed}
    claims: dict[str, dict[str, list[str]]] = {}
    for claimant, owner, schema in staging_collisions(by_name.values()):
        if owner in wanted:
            claims.setdefault(owner, {}).setdefault(schema, []).append(claimant)
    return {
        owner: (
            f"Source '{owner}' was not synced: dlt writes its merge-staging tables into "
            + " and into ".join(
                f"{schema}, the schema of {_names(sorted(names))}"
                for schema, names in sorted(by_schema.items())
            )
            + ", and empties same-named tables there. "
            "Rename one of the two sources, or set another dataset_name on one of them."
        )
        for owner, by_schema in claims.items()
    }


def staged_refresh_claim_refusal(
    project_root: Path, source_name: str, schemas: Iterable[str], given: Iterable[DataSource]
) -> str | None:
    """Why *source_name* must not run a staged full refresh using *schemas* (None: no claim on them).

    The refresh drops *schemas*, so it is refused when another configured source (enabled or not) or
    another source of this sync may write to one, and when the configuration cannot be read.
    """
    listed = list(schemas)
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("staged_refresh_config_unreadable", error_type=type(exc).__name__)
        return (
            f"Source '{source_name}' was not fully refreshed: .dango/sources.yml could not be read, "
            f"so Dango cannot tell whether another source loads into {listed[0]}, which a full "
            "refresh drops. Nothing was changed. Fix the file and run the refresh again."
        )
    others = [source for source in [*configured, *given] if source.name != source_name]
    claims = [
        (schema, sorted({s.name for s in others if schema.casefold() in schemas_of(s)}))
        for schema in listed
    ]
    claimed = [f"{schema}, the schema of {_names(names)}" for schema, names in claims if names]
    if not claimed:
        return None
    return (
        f"Source '{source_name}' was not fully refreshed: a full refresh stages its reload in "
        + " and in ".join(claimed)
        + f", and drops {'that schema' if len(claimed) == 1 else 'those schemas'}. "
        "Nothing was changed. Rename one of the two sources, or set another dataset_name on one "
        "of them. A sync without --full-refresh is not affected."
    )


def staged_refresh_content_refusal(
    connection: Any, source_name: str, schemas: Iterable[str]
) -> str | None:
    """Why the staged full refresh must not drop one of *schemas* (None: nothing foreign in them).

    A schema left by an earlier refresh is empty or holds dlt's `_dlt_version` table. Tables or
    views without it were not made by a refresh. Data that dlt itself loaded cannot be told apart
    from a leftover; sources.yml is what protects that (`staged_refresh_claim_refusal`).
    """
    for schema in schemas:
        rows = connection.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE lower(table_schema) = lower(?) ORDER BY table_name",
            [schema],
        ).fetchall()
        tables = [str(row[0]) for row in rows]
        if not tables or _DLT_VERSION_TABLE in {table.lower() for table in tables}:
            continue
        shown = ", ".join(tables[:5]) + (f" and {len(tables) - 5} more" if len(tables) > 5 else "")
        return (
            f"Source '{source_name}' was not fully refreshed: a full refresh drops the schema "
            f"{schema}, which holds tables that no earlier refresh made ({shown}). Nothing was "
            "changed. Copy what you need out of that schema, drop that schema, then run the "
            "refresh again."
        )
    return None
