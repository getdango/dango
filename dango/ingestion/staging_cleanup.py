"""dango/ingestion/staging_cleanup.py

Which dlt staging schemas (`<dataset>_staging`) the end of a sync may drop, and which sources a sync
must refuse because of them. A schema a configured source loads into is never dropped: a source
called `a_staging` writes `raw_a_staging`, the same name dlt uses for the merge-staging tables of
source `a`, and dlt empties same-named tables there after every sync of `a`, so `a` is not synced
while that source exists. Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.source_checks import staging_collisions
from dango.config.source_datasets import claimed_schemas
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = ["staging_collision_refusals", "staging_schemas_to_drop"]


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
