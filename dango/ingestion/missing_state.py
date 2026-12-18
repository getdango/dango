"""dango/ingestion/missing_state.py

Whether a plain sync may start a dlt pipeline from no saved position. With no state folder dlt
loads the source from the beginning, which writes rows already in the warehouse a second time (an
append table) when the warehouse already holds the source's data: a project copied or moved without
its ``.dlt/pipelines``, a position another project folder made (Dango 1.0.14 kept every project's in
one machine-wide folder), or a deleted folder. A folder that holds only dlt's never-run state
(``_state_version`` 0) counts as none (`_has_position()`): a full refresh makes it before it
extracts, and leaves it when it fails or is refused. `missing_state_refusal()` refuses such a sync
with the way out; Dango never guesses a position. A restore is the exception: it sets a position
newer than the restored warehouse aside on purpose, and the sync starts over (its append tables may
get rows twice); `restart_after_restore_note()` is what that sync says (B04). Read-only. Local
code: Windows, macOS, Linux.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from dango.ingestion.pipeline_home import (
    machine_pipelines_dir,
    operator_data_dir,
    position_of_this_warehouse,
    project_pipelines_dir,
)

__all__ = ["missing_state_refusal", "restart_after_restore_note", "safe_without_state"]


def _has_position(folder: Path) -> bool:
    """True when *folder*'s ``state.json`` is a state dlt saved after an extract.

    False when it is missing or unreadable, or is dlt's never-run state (``_state_version`` 0):
    what ``dlt.pipeline()`` writes before any extract, which a full refresh that failed or was
    refused leaves behind. Continuing from it would start from nothing. (``_local.first_run`` is
    not used: it stays true after a staged full refresh, whose state was saved by the staging run.)
    """
    try:
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    version = state.get("_state_version") if isinstance(state, dict) else None
    return isinstance(version, int) and not isinstance(version, bool) and version > 0


def _replace_only(source: Any, uses_replace_mode: bool) -> bool:
    """True when every selected resource of the dlt *source* replaces its table (no cursor to lose)."""
    from dango.ingestion.empty_guard import (
        mixes_replace_with_append_or_merge,
        resource_dispositions,
    )

    if not uses_replace_mode or mixes_replace_with_append_or_merge(source):
        return False
    dispositions = resource_dispositions(source)
    return bool(dispositions) and all(d in ("replace", "untouched") for d in dispositions.values())


def _merge_with_key(resource: Any) -> bool:
    """True for a resource that merges on a primary or merge key (not ``scd2``): loading its
    history again updates the same rows, so no saved position is needed to keep it correct."""
    from dango.ingestion.empty_guard import disposition_name

    try:
        if disposition_name(resource.write_disposition) != "merge":
            return False
        table = resource.compute_table_schema()
    except Exception:
        return False
    if table.get("x-merge-strategy") not in (None, "delete-insert", "upsert"):
        return False
    columns = table.get("columns") or {}
    return any(c.get("primary_key") or c.get("merge_key") for c in columns.values())


def safe_without_state(source: Any, uses_replace_mode: bool) -> bool:
    """True when starting from no saved position cannot load a row twice: every selected resource
    replaces its table (`_replace_only`) or merges on a key (`_merge_with_key`)."""
    from dango.ingestion.empty_guard import disposition_name

    if _replace_only(source, uses_replace_mode):
        return True
    try:
        selected = [r for r in source.resources.values() if getattr(r, "selected", True)]
    except Exception:
        return False
    return bool(selected) and all(
        _merge_with_key(r) or disposition_name(getattr(r, "write_disposition", None)) == "replace"
        for r in selected
    )


def _holds_data(
    duckdb_path: Path, schemas: list[str], pipeline_name: str, shared: bool
) -> bool | None:
    """Whether the warehouse holds this pipeline's data (None: it could not be read).

    A schema only this source writes counts when it has any base table not named ``_dlt_*``; a
    schema another source writes too counts only when its ``_dlt_pipeline_state`` names the
    pipeline (case ignored).
    """
    if not duckdb_path.exists():
        return False
    from dango.ingestion.pipeline_cleanup import pipeline_names_in_state_table

    try:
        import duckdb

        con = duckdb.connect(str(duckdb_path), read_only=True)
    except Exception:
        return None
    try:
        present = {
            str(row[0]).casefold()
            for row in con.execute(
                "SELECT DISTINCT table_schema FROM information_schema.tables"
            ).fetchall()
        }
        wanted = pipeline_name.casefold()
        for schema in (s for s in schemas if s in present):
            if wanted in {n.casefold() for n in pipeline_names_in_state_table(con, schema)}:
                return True
            if shared:
                continue
            row = con.execute(
                "SELECT COUNT(*) FROM information_schema.tables WHERE lower(table_schema) = ? "
                "AND table_type = 'BASE TABLE' AND NOT starts_with(table_name, '_dlt_')",
                [schema],
            ).fetchone()
            if row and row[0]:
                return True
        return False
    except Exception:
        return None
    finally:
        con.close()


def missing_state_refusal(
    project_root: Path,
    source_config: Any,
    pipeline_name: str,
    duckdb_path: Path,
    source: Any,
    uses_replace_mode: bool,
) -> str | None:
    """Why a plain sync must not start *pipeline_name* from no saved state, or None.

    None when ``DLT_DATA_DIR`` is set (the operator's folder, as before), the folder holds a saved
    position (`_has_position()`; a folder with dlt's never-run state does not), every
    selected resource replaces its table or merges on a key, a restore set a folder with a position aside (``<name>.pre-restore-*``:
    the restore's own duplicate-rows warning applies), or the warehouse holds none of this
    source's data. Otherwise the text names the way out (``--full-refresh``) and, only when a
    machine-wide folder of that name holds this warehouse's newest position, how to copy it in.
    """
    from dango.config.source_datasets import schemas_of

    if operator_data_dir():
        return None
    pipelines = project_pipelines_dir(project_root)
    folder = pipelines / pipeline_name
    if _has_position(folder) or safe_without_state(source, uses_replace_mode):
        return None
    if any(
        p.name.startswith(f"{pipeline_name}.pre-restore-") and _has_position(p)
        for p in _entries(pipelines)
    ):
        return None  # a restore set a real position aside: its duplicate-rows warning applies
    schemas = schemas_of(source_config)
    held = _warehouse_holds(project_root, source_config, pipeline_name, duckdb_path)
    if held is False:
        return None
    name = source_config.name
    if held is None:
        return (
            f"'{name}' was not synced: this project has no saved sync position for it "
            f"({folder}), and the warehouse could not be read to check whether it already holds "
            f"its data. Run the sync again when no other sync or tool is writing the warehouse."
        )
    text = (
        f"'{name}' was not synced: the warehouse already holds its data ({schemas[0]}), but this "
        f"project has no saved sync position for it ({folder}). A sync now would start from the "
        f"beginning and could load rows that are already there a second time. This happens when "
        f"the project folder was copied or moved, when the position was made by another project "
        f"folder (before Dango 1.0.15 every project on this computer kept it in "
        f"{machine_pipelines_dir()}), or when it was deleted, or when a restore set it aside (a restore always does, since "
        f"that position may be newer than the restored warehouse). To reload '{name}' from the start, "
        f"replacing its tables: dango sync {name} --full-refresh (rows the source no longer "
        f"returns are lost)."
    )
    machine = machine_pipelines_dir() / pipeline_name
    if machine.is_dir() and position_of_this_warehouse(project_root, machine):
        # Only a folder whose state is the newest this warehouse loaded: any other copy is stale
        # or another project's, and following the hint would load rows twice or skip rows.
        text += (
            f" {machine} holds the position this warehouse last loaded; to continue from it "
            f"instead, copy that folder to {folder} (in place of anything there) and sync again. "
            f"If another project folder "
            f"also synced with it before Dango 1.0.15, rows this project never got stay missing "
            f"that way; the full refresh above brings them back."
        )
    return text


def _warehouse_holds(
    project_root: Path, source_config: Any, pipeline_name: str, duckdb_path: Path
) -> bool | None:
    """`_holds_data` for *source_config*'s schemas (shared when another configured source writes
    one of them too)."""
    from dango.config.loader import ConfigLoader
    from dango.config.source_datasets import schemas_of

    schemas = schemas_of(source_config)
    try:
        others = [
            s
            for s in ConfigLoader(project_root).load_sources_config().sources
            if s.name != source_config.name
        ]
    except Exception:
        others = []
    shared = any(set(schemas_of(s)) & set(schemas) for s in others)
    return _holds_data(duckdb_path, schemas, pipeline_name, shared)


def _set_aside_by_restore(pipelines: Path, pipeline_name: str) -> Path | None:
    """A position a restore set aside for *pipeline_name*, or None.

    A local restore renames ``<name>`` to ``<name>.pre-restore-<stamp>``; a server restore renames
    the whole folder to ``pipelines.pre-restore-<stamp>``.
    """
    kept = [p for p in _entries(pipelines) if p.name.startswith(f"{pipeline_name}.pre-restore-")]
    kept += [
        p / pipeline_name
        for p in _entries(pipelines.parent)
        if p.name.startswith(f"{pipelines.name}.pre-restore-")
    ]
    found = sorted((p for p in kept if _has_position(p)), key=lambda p: p.name)
    return found[-1] if found else None


def restart_after_restore_note(
    project_root: Path,
    source_config: Any,
    pipeline_name: str,
    duckdb_path: Path,
    source: Any,
    uses_replace_mode: bool,
) -> str | None:
    """What a plain sync says when it starts over because a restore set its position aside (B04).

    None unless: the folder has no position, a restore set one aside, a selected resource could
    load a row twice from no position (not every one replaces its table or merges on a key), and
    the restored warehouse holds this source's data. The sync is not refused (giving back the
    newer position would skip the rows loaded since the backup); the note says what may be stored
    twice and how to check. Never raises.
    """
    from dango.config.source_datasets import schemas_of

    try:
        pipelines = project_pipelines_dir(project_root)
        if _has_position(pipelines / pipeline_name):
            return None
        kept = _set_aside_by_restore(pipelines, pipeline_name)
        if kept is None or safe_without_state(source, uses_replace_mode):
            return None
        if not _warehouse_holds(project_root, source_config, pipeline_name, duckdb_path):
            return None
        schema = schemas_of(source_config)[0]
    except Exception:
        return None
    name = source_config.name
    return (
        f"Note: '{name}' is starting from the beginning: a restore set its saved sync position "
        f"aside ({kept.parent.name + '/' if kept.name == pipeline_name else ''}{kept.name}); a "
        "restore always does, since that position may be newer than the restored warehouse. "
        "Tables that add rows each sync "
        "(append) may now get rows the restored warehouse already holds a second time; nothing "
        f"is deleted. To check after this sync: SELECT <key>, COUNT(*) FROM {schema}.<table> "
        "GROUP BY <key> HAVING COUNT(*) > 1. If the source can still return its full history, "
        f"`dango sync {name} --full-refresh` reloads it cleanly instead (rows it no longer "
        "returns are lost)."
    )


def _entries(folder: Path) -> list[Path]:
    try:
        return list(folder.iterdir())
    except OSError:
        return []
