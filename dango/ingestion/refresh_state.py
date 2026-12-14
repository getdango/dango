"""dango/ingestion/refresh_state.py

Incremental state for a staged `--full-refresh`: the staging pipeline extracted the whole source from
the initial value, so its final dlt state says where the refreshed data ends. The real pipeline must
adopt that state once the refreshed tables are swapped in, or its next plain sync re-reads (and, for
append tables, duplicates) every row between its old cursor and the end of the refresh.
"""

from __future__ import annotations

import copy
from typing import Any


def _schema_named_after(pipeline_name: str) -> str:
    """The schema name dlt gives a pipeline that has none yet (``_pipeline`` suffix dropped)."""
    from dlt.extract.utils import make_schema_with_default_name

    return str(make_schema_with_default_name(pipeline_name))


def staged_source_state(staging_pipeline: Any, pipeline: Any = None) -> dict[str, Any]:
    """Copy of the source state (``{schema name: {"resources": {...}, ...}}``) of a staging pipeline,
    keyed as *pipeline* (the real one) keys it.

    dlt keys the state by schema name. A ``dlt.source`` has its own schema, so its key is the same
    in both pipelines. A bare resource (a ``dlt_native`` function that returns a ``DltResource``)
    has none: dlt puts it in the pipeline's default schema, which a new pipeline names after
    itself, so the staging pipeline keys it ``<pipeline>_fullrefresh_staging`` and the real one's
    next sync reads its default schema's key (named after the real pipeline when it has none yet).
    That one key is renamed (N6: kept as is, the real cursor stayed behind and the next plain sync
    appended the refreshed rows again); every other key is left as it is.

    Read before the swap so a failure here leaves the destination untouched.
    """
    sources = copy.deepcopy(dict(staging_pipeline.state.get("sources") or {}))
    if pipeline is None:
        return sources
    staged_key = _schema_named_after(staging_pipeline.pipeline_name)
    real_key = pipeline.default_schema_name or _schema_named_after(pipeline.pipeline_name)
    if staged_key in sources and staged_key != real_key:
        moved = sources.pop(staged_key)
        if real_key in sources:  # a source named like the real schema, extracted beside it
            _merge(sources[real_key], moved)
        else:
            sources[real_key] = moved
    return sources


def _merge(target: dict[str, Any], staged_source: dict[str, Any]) -> None:
    """Write one schema's staged state into *target*: whole resources, other keys replaced."""
    for key, value in staged_source.items():
        if key == "resources" and isinstance(value, dict):
            target.setdefault("resources", {}).update(copy.deepcopy(value))
        else:
            target[key] = copy.deepcopy(value)


def adopt_staged_state(pipeline: Any, staged: dict[str, Any]) -> None:
    """Write the staged source state (`staged_source_state(..., pipeline)`) into *pipeline*'s local
    dlt state.

    Per schema, each resource the staging pipeline extracted gets its staged state as a whole (cursor
    value, boundary row hashes and any other resource state); resources it did not extract (a
    narrowed run) and other schemas keep theirs. Source-level keys of the staged state replace the
    real ones. dlt saves the state file only when the state changed.

    Runs with an empty *staged* too (a source with no cursor or resource state): the real pipeline
    then still holds dlt's never-run state (``_state_version`` 0, no ``sources``), which
    `missing_state` counts as no position, so every later plain sync would be refused. Adding
    ``sources`` makes dlt save it as a state that ran.
    """
    with pipeline.managed_state() as state:
        sources = state.setdefault("sources", {})
        for schema_name, staged_source in staged.items():
            _merge(sources.setdefault(schema_name, {}), staged_source)
