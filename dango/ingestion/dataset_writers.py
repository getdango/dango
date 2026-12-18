"""dango/ingestion/dataset_writers.py

Which other dlt pipelines have loaded rows into a dataset, and which tables each one wrote: the
evidence that a table of a shared dataset holds rows of another source, configured or removed.

A pipeline counts only when both hold: its local `state.json` names the dataset, and the dataset's
`_dlt_pipeline_state` records it (dlt writes that row with the pipeline's first load, so a first
sync that was refused before it loaded does not count). A pipeline no configured source uses (a
removed source's) must also have been made in this project folder (`made_by_project`); a configured
source's pipeline need not, so moving or renaming the project folder keeps the protection (the
warehouse's own record is the evidence). Its tables are those its local dlt schema lists. A
pipeline whose local folder is gone is not known, and neither is one whose only load into the
dataset was a staged `--full-refresh` (its local schema lists no tables until its next plain sync):
that never refuses anything.
Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dango.config.source_datasets import dlt_dataset_name
from dango.ingestion.pipeline_cleanup import made_by_project
from dango.logging import get_logger
from dango.validation import quote_identifier

logger = get_logger(__name__)

__all__ = [
    "LoadTables",
    "Writer",
    "load_tables",
    "loaded_writers",
    "local_writers",
    "saved_dataset",
    "saved_incremental_tables",
]

# `_backup_dlt_state()` copies state.json and schemas/ into `<pipeline>_backup_<stamp>`
_BACKUP = re.compile(r".+_backup_\d{8}_\d{6}")

Read = Callable[[str, list[Any]], list[tuple[Any, ...]]]


@dataclass(frozen=True)
class Writer:
    """One local dlt pipeline of this project that loads into a dataset."""

    pipeline: str
    folder: Path
    tables: frozenset[str]  # case-folded, dlt's own `_dlt_*` tables left out


def _pipelines_dir(project_root: Path) -> Path:
    """This project's pipeline folders (`pipeline_home.project_pipelines_dir`), never dlt's
    machine-wide folder: 1.0.14's copies there are stale or another project's."""
    from dango.ingestion.pipeline_home import project_pipelines_dir

    return project_pipelines_dir(project_root)


def _schema_tables(folder: Path) -> frozenset[str]:
    tables: set[str] = set()
    for path in sorted((folder / "schemas").glob("*.schema.json")):
        try:
            listed = json.loads(path.read_text(encoding="utf-8")).get("tables") or {}
        except Exception as exc:
            logger.debug("dataset_writer_schema_unreadable", error_type=type(exc).__name__)
            continue
        tables |= {str(name).casefold() for name in listed if not str(name).startswith("_dlt")}
    return frozenset(tables)


def saved_dataset(project_root: Path, pipeline_name: str) -> tuple[str | None, frozenset[str]]:
    """The dataset the local state of *pipeline_name* in *project_root* names (None: none or
    unreadable), and the tables its local schema lists. Read it before `dlt.pipeline()`, which may
    rewrite the state, and after `pipeline_home.adopt_machine_state()`."""
    if not pipeline_name or Path(pipeline_name).name != pipeline_name:
        return None, frozenset()
    folder = _pipelines_dir(project_root) / pipeline_name
    try:
        configured = json.loads((folder / "state.json").read_text(encoding="utf-8"))["dataset_name"]
    except Exception:
        return None, frozenset()
    if not isinstance(configured, str) or not configured:
        return None, frozenset()
    return configured, _schema_tables(folder)


def saved_incremental_tables(
    project_root: Path, pipeline_name: str, schema_name: str | None = None, shared: bool = False
) -> frozenset[str]:
    """Top-level tables (case-folded) of the dlt source *schema_name* (None: every schema of the
    folder) that a plain sync of a moved source would not fully reload: a table that is not
    `replace`, when *shared* (the old dataset is shared: its rows there are the only copy, saved
    position or not); otherwise an `scd2` table, or an append/merge table of a schema with any saved
    state in state.json (a cursor of the resource, the parent resource or the source: a source
    without saved state re-extracts every row each run). Empty when unreadable."""
    if not pipeline_name or Path(pipeline_name).name != pipeline_name:
        return frozenset()
    folder = _pipelines_dir(project_root) / pipeline_name
    try:
        saved = json.loads((folder / "state.json").read_text(encoding="utf-8")).get("sources")
    except Exception:
        saved = None
    sources = saved if isinstance(saved, dict) else {}
    found: set[str] = set()
    for path in sorted((folder / "schemas").glob("*.schema.json")):
        try:
            schema = json.loads(path.read_text(encoding="utf-8"))
            listed = schema.get("tables") or {}
        except Exception:
            continue
        name = str(schema.get("name") or path.name.removesuffix(".schema.json"))
        if schema_name is not None and name != schema_name:
            continue
        has_state = bool(sources.get(name))
        for table_name, table in listed.items():
            if str(table_name).startswith("_dlt") or not isinstance(table, dict):
                continue
            if table.get("parent") or table.get("write_disposition") in (None, "replace", "skip"):
                continue
            if shared or has_state or table.get("x-merge-strategy") == "scd2":
                found.add(str(table_name).casefold())
    return frozenset(found)


def _local_writer(
    folder: Path, dataset: str, project_root: Path, configured_names: set[str]
) -> Writer | None:
    if _BACKUP.fullmatch(folder.name) or not folder.is_dir():
        return None
    try:
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        configured = state.get("dataset_name")
        named = str(state.get("pipeline_name") or "")
    except Exception:
        return None
    if not isinstance(configured, str) or named.casefold() != folder.name.casefold():
        return None
    wanted = dataset.casefold()
    if wanted not in (configured.casefold(), dlt_dataset_name(configured).casefold()):
        return None
    if folder.name.casefold() not in configured_names and not made_by_project(folder, project_root):
        return None
    tables = _schema_tables(folder)
    return Writer(folder.name, folder, tables) if tables else None


def local_writers(
    project_root: Path, dataset: str, own: Iterable[str], configured: Iterable[str] = ()
) -> list[Writer]:
    """Local dlt pipelines, other than *own* (any case), whose state names *dataset*.

    A pipeline whose name is not in *configured* (the pipeline names configured sources use) must
    have been made in *project_root*. Reads local files only (never the warehouse); an unreadable
    folder or file is left out.
    """
    skip = {name.casefold() for name in own if name}
    configured_names = {name.casefold() for name in configured if name}
    try:
        folders = sorted(_pipelines_dir(project_root).iterdir())
    except OSError:
        return []
    found = []
    for folder in folders:
        if folder.name.casefold() in skip:
            continue
        writer = _local_writer(folder, dataset, project_root, configured_names)
        if writer is not None:
            found.append(writer)
    return found


def loaded_writers(
    candidates: list[Writer], dataset: str, read: Read
) -> tuple[list[Writer], set[str]]:
    """Those of *candidates* that have loaded into *dataset*, and the dataset's tables (case-folded).

    *read* runs one query with parameters. Raises when the warehouse cannot be read.
    """
    found = read(
        "SELECT table_schema, table_name FROM information_schema.tables "
        "WHERE lower(table_schema) = lower(?)",
        [dataset],
    )
    present = {str(table).casefold() for _, table in found}
    loaded: set[str] = set()
    for schema, table in found:
        if str(table).casefold() == "_dlt_pipeline_state":
            rows = read(
                f"SELECT DISTINCT pipeline_name FROM {quote_identifier(str(schema))}."
                f"{quote_identifier(str(table))}",
                [],
            )
            loaded |= {str(name).casefold() for (name,) in rows if name}
    return [w for w in candidates if w.pipeline.casefold() in loaded], present


@dataclass(frozen=True)
class LoadTables:
    """What loading every waiting package of a pipeline does to its tables (case-folded names)."""

    removes: frozenset[str]  # rows not in the packages go: replace chains, scd2, refresh modes
    adds: frozenset[str]  # rows are added or updated by key: append and merge tables


def _root(parents: dict[str, str], table: str) -> str:
    seen = {table}
    while table in parents and parents[table] not in seen:
        table = parents[table]
        seen.add(table)
    return table


def _rewrites_all(table: dict[str, Any]) -> bool:
    """True for a root table whose load removes rows that the new data does not hold."""
    disposition = table.get("write_disposition")
    if disposition == "replace":
        return True
    if disposition != "merge" or table.get("x-merge-strategy") != "scd2":
        return False
    # scd2 retires every row missing from the load, unless a merge key scopes it
    return not any(column.get("merge_key") for column in (table.get("columns") or {}).values())


def load_tables(pipeline: Any) -> LoadTables:
    """The tables dlt's next `load()` of *pipeline* changes (every waiting normalized package).

    Raises when the packages cannot be listed or read.
    """
    removes: set[str] = set()
    adds: set[str] = set()
    for load_id in sorted(pipeline.list_normalized_load_packages()):
        info = pipeline.get_load_package_info(load_id)
        tables = info.schema.tables
        parents = {name: t["parent"] for name, t in tables.items() if t.get("parent")}
        written = {
            job.job_file_info.table_name
            for state, jobs in info.jobs.items()
            if state != "failed_jobs"
            for job in jobs
        }
        roots = {_root(parents, name) for name in written if not name.startswith("_dlt")}
        rewritten = {root for root in roots if _rewrites_all(tables.get(root) or {})}
        state = pipeline.get_load_package_state(load_id)
        for key in ("dropped_tables", "truncated_tables"):
            for table in state.get(key) or ():
                rewritten.add(table["name"] if isinstance(table, dict) else str(table))
        for name in tables:
            if name.startswith("_dlt"):
                continue
            if name in rewritten or _root(parents, name) in rewritten:
                removes.add(name.casefold())
            elif name in written:
                adds.add(name.casefold())
    return LoadTables(frozenset(removes), frozenset(adds - removes))
