"""dango/ingestion/pipeline_claims.py

Which dlt pipeline folders a `--full-refresh` may drop or rewrite. dlt keeps a pipeline's saved
positions (incremental cursors) and its rows waiting to load in one folder per pipeline name, shared
by every source that uses that name, and a full refresh drops the waiting packages and rewrites or
deletes that folder. `shared_pipeline_refusal()` refuses the full refresh of a source that shares its
pipeline name with another source. `staging_pipeline_refusal()` refuses a staged full refresh whose
own staging pipeline (`<pipeline>_fullrefresh_staging`, deleted before and after) is another
source's pipeline, or whose folder holds another pipeline's state. Both compare names with case
ignored (one folder on macOS and Windows) and count configured sources (enabled or not) and the
sources of this sync; an unreadable `sources.yml` refuses. `shared_pipeline_notes()` is the
`dango validate` warning a plain sync of such a source prints (it refuses nothing).
`other_pipeline_users()` names the other sources on a pipeline (the aborted-load refusal). Local code:
Windows, macOS and Linux.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.source_datasets import dlt_dataset_name, pipeline_name_of
from dango.ingestion.shared_dataset import shared_pipeline_warnings
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "other_pipeline_users",
    "shared_pipeline_notes",
    "shared_pipeline_refusal",
    "staging_pipeline_refusal",
]


def _users_of(
    project_root: Path, source_name: str, pipeline_name: str, given: Iterable[DataSource]
) -> list[str] | None:
    """Other sources whose dlt pipeline is *pipeline_name* (None: sources.yml cannot be read)."""
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("pipeline_claims_config_unreadable", error_type=type(exc).__name__)
        return None
    wanted = pipeline_name.casefold()
    return sorted(
        {
            s.name
            for s in [*configured, *given]
            if s.name != source_name and (pipeline_name_of(s) or "").casefold() == wanted
        }
    )


def other_pipeline_users(
    project_root: Path, source_name: str, pipeline_name: str, given: Iterable[DataSource]
) -> list[str]:
    """The other sources whose dlt pipeline is *pipeline_name* (empty when sources.yml cannot be
    read: the full refresh then says that itself)."""
    return _users_of(project_root, source_name, pipeline_name, given) or []


def _quoted(names: list[str]) -> str:
    quoted = ", ".join(f"'{name}'" for name in names)
    return f"source {quoted}" if len(names) == 1 else f"sources {quoted}"


def _unreadable(source_name: str, pipeline_name: str) -> str:
    return (
        f"Source '{source_name}' was not fully refreshed: .dango/sources.yml could not be read, so "
        f"Dango cannot tell whether another source uses the dlt pipeline '{pipeline_name}', whose "
        "saved positions and waiting rows a full refresh drops. Nothing was changed. Fix the file "
        "and run the refresh again."
    )


def shared_pipeline_refusal(
    project_root: Path, source_name: str, pipeline_name: str, given: Iterable[DataSource]
) -> str | None:
    """Why *source_name* must not be fully refreshed: another source uses its dlt pipeline.

    The other source shares its saved positions and rows waiting to load. A full refresh drops the
    waiting packages and rewrites (replace-only: deletes) the folder, and Dango cannot tell whose
    they are, even by dlt source name (two copies of one connector have the same one). A plain sync
    is not refused.
    """
    others = _users_of(project_root, source_name, pipeline_name, given)
    if others is None:
        return _unreadable(source_name, pipeline_name)
    if not others:
        return None
    verb = "uses" if len(others) == 1 else "use"
    return (
        f"Source '{source_name}' was not fully refreshed: {_quoted(others)} {verb} the same dlt "
        f"pipeline name '{pipeline_name}', so they share saved positions and rows waiting to load, "
        "and a full refresh drops or rewrites them for every source on that pipeline. Nothing was "
        "changed. Give each source its own pipeline_name (`dango validate` explains how), then run "
        "the full refresh again. A sync without --full-refresh is not affected."
    )


def shared_pipeline_notes(
    project_root: Path, source_name: str, given: Iterable[DataSource]
) -> list[str]:
    """The `dango validate` warning for each other source that shares *source_name*'s pipeline.

    For a plain sync, which is not refused: two copies of one connector on one pipeline share one
    saved position, so the second can silently miss earlier rows. Nothing when sources.yml cannot
    be read (the sync itself reports that).
    """
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("pipeline_claims_config_unreadable", error_type=type(exc).__name__)
        return []
    by_name = {s.name: s for s in [*configured, *given]}
    me = by_name.get(source_name)
    if me is None:
        return []
    others = sorted((s for s in by_name.values() if s.name != source_name), key=lambda s: s.name)
    return [text for other in others for _, text in shared_pipeline_warnings([me, other])]


def _folder_dataset(folder: Path) -> str | None:
    """The dataset a dlt pipeline folder's ``state.json`` loads into (None: no readable state)."""
    try:
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    dataset = state.get("dataset_name") if isinstance(state, dict) else None
    return dataset if isinstance(dataset, str) else None


def staging_pipeline_refusal(
    project_root: Path,
    source_name: str,
    pipeline_name: str,
    dataset: str,
    folder: Path,
    given: Iterable[DataSource],
) -> str | None:
    """Why the staged full refresh must not use (and delete) its staging pipeline *pipeline_name*.

    Refused when another source uses a pipeline of that name, and when *folder* holds the state of
    a pipeline that loads into another dataset than the refresh's own *dataset* (a removed source's,
    another project's). A folder with no readable state is a leftover and is deleted as before.
    """
    claimants = _users_of(project_root, source_name, pipeline_name, given)
    if claimants is None:
        return _unreadable(source_name, pipeline_name)
    lead = (
        f"Source '{source_name}' was not fully refreshed: a full refresh reloads through a dlt "
        f"pipeline called {pipeline_name} and deletes that pipeline's folder"
    )
    if claimants:
        return (
            f"{lead}, which is the pipeline of {_quoted(claimants)} (its saved positions and rows "
            "waiting to load). Nothing was changed. Set another pipeline_name on "
            f"{'that source' if len(claimants) == 1 else 'those sources'}."
        )
    held = _folder_dataset(folder)
    # state.json keeps the configured name; 1.0.14 named its staging dataset from it unrewritten
    if held is not None and dataset.casefold() not in {
        held.casefold(),
        dlt_dataset_name(held).casefold(),
    }:
        return (
            f"{lead} ({folder}), but that folder holds another pipeline, which loads into {held} "
            "(a removed source's, or another project's). Nothing was changed. If that pipeline is "
            "no longer used, delete the folder, then run the refresh again."
        )
    return None
