"""dango/ingestion/pipeline_cleanup.py

Ends the local dlt pipeline state (incremental cursor, kept packages) of a source whose data is gone.
Used by `dango source remove` and `dango db clean`. The folders are this project's own
(`pipeline_home.py`). Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

from dango.config.models import DataSource
from dango.config.source_datasets import dataset_name_of, pipeline_name_of, schemas_of
from dango.ingestion.pipeline_home import adopt_machine_state, made_by_project, owns_pipeline_dir
from dango.ingestion.shared_dlt_folder import machine_folder_refusal
from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "StateDrop",
    "clear_state_of_removed_source",
    "dataset_name_of",
    "drop_local_pipeline_state",
    "made_by_project",
    "names_to_clear",
    "read_state_names",
    "state_note",
    "will_be_removed",
    "pipeline_name_of",
    "pipeline_names_in_state_table",
    "pipeline_names_in_use",
    "warehouse_has_data_for",
]


def pipeline_names_in_use(sources: Iterable[DataSource]) -> set[str]:
    """Pipeline names of the dlt-backed sources in *sources*, case-folded.

    Compare with ``name.casefold()``: on macOS and Windows ``KEPT`` and ``kept`` are one directory.
    """
    return {name.casefold() for name in map(pipeline_name_of, sources) if name}


def warehouse_has_data_for(duckdb_path: Path, source: DataSource) -> bool:
    """True when the warehouse still holds any table of a schema the source may write to.

    Conservative: a warehouse that cannot be read (locked, corrupt) counts as holding data, so the
    cursor is kept. A missing warehouse file holds none.
    """
    if not duckdb_path.exists():
        return False
    try:
        import duckdb

        con = duckdb.connect(str(duckdb_path), read_only=True)
        try:
            first, second = (schemas_of(source) * 2)[:2]  # one or two candidate schemas
            row = con.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE lower(table_schema) IN (?, ?)",
                [first, second],
            ).fetchone()
        finally:
            con.close()
    except Exception:
        return True
    return bool(row and row[0])


def pipeline_names_in_state_table(conn: Any, schema: str) -> set[str]:
    """Pipeline names recorded in ``<schema>._dlt_pipeline_state`` (empty when unreadable)."""
    qualified = '"' + schema.replace('"', '""') + '"._dlt_pipeline_state'
    try:
        rows = conn.execute(
            "SELECT DISTINCT pipeline_name FROM query_table(?)", [qualified]
        ).fetchall()
    except Exception:
        return set()
    return {str(row[0]) for row in rows if row[0]}


class StateDrop(NamedTuple):
    """What happened to one pipeline directory: removed, absent, foreign or shared (kept), failed.

    ``shared``: the project's ``.dlt/pipelines`` is dlt's machine-wide folder (a project in the
    home folder); *error* then holds `shared_dlt_folder.machine_folder_refusal()`'s text.
    """

    status: str
    error: str = ""


def _own_state_dir(pipeline_name: str, project_root: Path) -> Path:
    """This project's folder of *pipeline_name* (``ValueError``: not a single path component).

    First makes ``<project>/.dlt/pipelines`` (copying this project's 1.0.14 folders, once), so a
    folder removed here is never brought back later from a stale machine-wide copy.
    """
    from dango.ingestion.dlt_runner import _checked_pipeline_dir

    path = _checked_pipeline_dir(pipeline_name, project_root)
    adopt_machine_state(project_root)
    return path


def will_be_removed(pipeline_name: str, project_root: Path) -> bool:
    """True when ``drop_local_pipeline_state`` would remove the directory now."""
    try:
        if machine_folder_refusal(project_root) is not None:
            return False
        path = _own_state_dir(pipeline_name, project_root)
        return path.is_dir() and owns_pipeline_dir(path, project_root)
    except Exception:
        return False


def drop_local_pipeline_state(pipeline_name: str, project_root: Path) -> StateDrop:
    """Remove ``<pipelines dir>/<pipeline_name>`` (the local state of one pipeline).

    Only that exact directory, only for a name that is a single path component, and only when it is
    this project's (`owns_pipeline_dir`: inside the project's own ``.dlt/pipelines``, or, in an
    operator's ``DLT_DATA_DIR`` outside the project, created in *project_root*; another project's
    cursor is never deleted: ``foreign``). Nothing at all when the pipelines dir is dlt's
    machine-wide folder (a project in the home folder: ``shared``, nothing made or changed). Best
    effort: never raises; ``failed`` carries the error type. The pipelines dir is the one every sync
    of this project uses.
    """
    try:
        refusal = machine_folder_refusal(project_root)
        if refusal is not None:
            return StateDrop("shared", refusal)
        path = _own_state_dir(pipeline_name, project_root)
        if not path.is_dir():
            return StateDrop("absent")
        if not owns_pipeline_dir(path, project_root):
            return StateDrop("foreign")
        shutil.rmtree(path)
        return StateDrop("removed")
    except ValueError:
        return StateDrop("absent")
    except Exception as exc:
        logger.warning("local_pipeline_state_not_removed", error_type=type(exc).__name__)
        return StateDrop("failed", type(exc).__name__)


def state_note(pipeline_name: str, drop: StateDrop) -> str | None:
    """The one console line for *drop* (plain ASCII; None when there is nothing to say)."""
    again = f"If '{pipeline_name}' is added again and loads no rows, run: "
    command = f"dango sync {pipeline_name} --full-refresh"
    if drop.status == "removed":
        return f"Cleared the local sync state for '{pipeline_name}'"
    if drop.status == "foreign":
        return (
            f"Kept the local sync state for '{pipeline_name}': it was created in another "
            f"folder. {again}{command}"
        )
    if drop.status == "shared":
        return f"Kept the local sync state for '{pipeline_name}': {drop.error}"
    if drop.status == "failed":
        return (
            f"Could not clear the local sync state for '{pipeline_name}' ({drop.error}); "
            f"{again[0].lower()}{again[1:]}{command}"
        )
    return None


def read_state_names(duckdb_path: Path, schemas: Iterable[str]) -> dict[str, set[str]]:
    """Pipeline names per schema from ``<schema>._dlt_pipeline_state`` (read-only; {} if unreadable)."""
    wanted = list(schemas)
    if not wanted:
        return {}
    try:
        import duckdb

        con = duckdb.connect(str(duckdb_path), read_only=True)
        try:
            return {schema: pipeline_names_in_state_table(con, schema) for schema in wanted}
        finally:
            con.close()
    except Exception:
        return {}


def names_to_clear(
    names_by_schema: dict[str, set[str]], schemas: Iterable[str], sources: Iterable[DataSource]
) -> list[str]:
    """Pipeline names of the dropped state tables of *schemas*, minus names a source still uses.

    A schema whose state table named nothing falls back to the source name in ``raw_<name>``.
    """
    names: set[str] = set()
    for schema in schemas:
        names |= names_by_schema.get(schema, set()) or {schema.removeprefix("raw_")}
    in_use = pipeline_names_in_use(sources)
    return sorted(name for name in names if name.casefold() not in in_use)


def clear_state_of_removed_source(
    project_root: Path, source: DataSource, others: list[Any], result: Any
) -> None:
    """End a removed source's local dlt state when the warehouse holds no data for it.

    While its tables remain (``dango db clean`` has not run) the cursor stays: a source added again
    must continue from it, or every row would load a second time. A pipeline name that one of the
    *others* (the sources that remain) still uses stays too, and so does a directory created in
    another project folder. Sets ``result.pipeline_state_cleared`` and, when the directory stayed or
    could not be removed, appends one line to ``result.warnings``. Never raises.
    """
    try:
        name = pipeline_name_of(source)
        if name is None or name.casefold() in pipeline_names_in_use(others):
            return
        if warehouse_has_data_for(project_root / "data" / "warehouse.duckdb", source):
            return
        drop = drop_local_pipeline_state(name, project_root)
        result.pipeline_state_cleared = drop.status == "removed"
        note = state_note(name, drop)
        if note and not result.pipeline_state_cleared:
            result.warnings.append(note)
    except Exception:
        return
