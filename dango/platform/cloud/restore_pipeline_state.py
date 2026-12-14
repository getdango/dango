"""dango/platform/cloud/restore_pipeline_state.py

What a restore does about dlt's local pipeline state: reset it (local restore, and the server's
shell steps) and warn (all restores).
"""

from __future__ import annotations

import shlex
import time
from pathlib import Path

from dango.platform.cloud.backup_restore import AS_SERVICE_USER, PIPELINE_STATE_DIR, WAREHOUSE_FILE

#: Shown by every restore that brings back a warehouse (ASCII, one line). The state is moved aside
#: and Dango does not rebuild it from the warehouse, so incremental loads start over.
DUPLICATE_ROWS_WARNING = (
    "The next sync (scheduled syncs included) of an append-type source (or merge without a key) "
    "may load rows that are already in the restored warehouse again (duplicates). Dango does not "
    "prevent or repair this yet. To check after that sync, look for repeated keys, for example: "
    "SELECT <key>, COUNT(*) FROM <schema>.<table> GROUP BY <key> HAVING COUNT(*) > 1 (the schema "
    "is raw_<source> unless the source sets dataset_name; nested <table>__<child> tables are "
    "duplicated along with their parent). Do not use --full-refresh as a fix without checking "
    "the source first: history it can no longer return is lost."
)


def pipeline_names(project_root: Path) -> list[str] | None:
    """Pipeline names of the project's sources (``None`` if sources.yml cannot be loaded)."""
    import yaml

    from dango.config.loader import ConfigLoader
    from dango.exceptions import DangoError

    try:
        sources = ConfigLoader(project_root).load_sources_config().sources
    except (DangoError, yaml.YAMLError, OSError):
        return None
    # Same rule as _resolve_pipeline_and_dataset_name in dango/cli/commands/source.py
    # (platform code cannot import cli); keep the two in step.
    return [
        (src.dlt_native.pipeline_name if src.dlt_native else None) or src.name for src in sources
    ]


def set_aside_pipeline_state(
    names: list[str],
    extra_root: Path | None = None,
    journal: list[tuple[Path, Path]] | None = None,
    project_root: Path | None = None,
    kept_foreign: list[Path] | None = None,
) -> list[Path]:
    """Move the local dlt state of pipelines *names* aside, next to themselves.

    Dango keeps it in the project's ``.dlt/pipelines/<name>`` (pass that as *extra_root*); with
    ``DLT_DATA_DIR`` set, in ``$DLT_DATA_DIR/pipelines/<name>`` too, which may be shared by other
    projects, so only these pipelines are touched (links are renamed, never followed). dlt's
    machine-wide folder, where Dango 1.0.14 kept state, is never touched without ``DLT_DATA_DIR``:
    it is no longer this project's.  A restored warehouse older than that state would otherwise never
    reload the rows loaded in between.  Dango does not rebuild the state from the
    warehouse, so the next sync starts from the beginning and append-type sources can load
    duplicate rows (:data:`DUPLICATE_ROWS_WARNING`).  The target is
    ``<name>.pre-restore-<stamp>`` (numbered if taken).
    *extra_root* is a second pipelines directory handled the same way (the server's web
    service keeps its state in the project's ``.dlt/pipelines``, whatever the caller's
    environment).  Each ``(old, new)`` pair is added to *journal* before its rename, so a caller
    interrupted here can still tell what moved.  Returns the new locations.

    A folder under a root outside the project (an operator's ``DLT_DATA_DIR`` shared by several
    projects) is moved only when `owns_pipeline_dir` proves it is this project's (*project_root*,
    by default the project *extra_root* belongs to); another project's is left in place and added
    to *kept_foreign*: moving it would make that project's next sync start over.
    """
    from dango.ingestion.pipeline_home import (
        machine_pipelines_dir,
        operator_data_dir,
        owns_pipeline_dir,
    )

    if project_root is None and extra_root is not None:
        project_root = extra_root.parent.parent

    roots = [machine_pipelines_dir()] if operator_data_dir() else []
    if extra_root is not None and extra_root not in roots:
        roots.append(extra_root)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    moved: list[Path] = []
    for root in roots:
        for name in sorted(set(names)):
            if Path(name).name != name or name in ("", ".", ".."):
                continue
            live = root / name
            if not (live.exists() or live.is_symlink()):
                continue
            if root != extra_root and not (
                project_root is not None and owns_pipeline_dir(live, project_root)
            ):
                if kept_foreign is not None:
                    kept_foreign.append(live)
                continue
            kept = root / f"{name}.pre-restore-{stamp}"
            n = 0
            while kept.exists() or kept.is_symlink():
                n += 1
                kept = root / f"{name}.pre-restore-{stamp}-{n}"
            if journal is not None:
                journal.append((live, kept))
            live.replace(kept)
            moved.append(kept)
    return moved


def set_aside_pipeline_state_cmd(project_dir: str, stamp: str) -> str:
    """Server shell step moving the live dlt state aside, for a warehouse about to be replaced.

    Local state newer than the restored warehouse would leave out the rows loaded since the
    backup (see :data:`DUPLICATE_ROWS_WARNING`).  Moved (not deleted) to
    ``.dlt/pipelines.pre-restore-<stamp>`` (numbered if taken) as the service user; the server
    sets ``DLT_DATA_DIR`` to the project's ``.dlt``.  Run it in the warehouse's ``before_rename``
    (``backup_restore.restore_file_cmd``), right before the rename, with ``k=`` in its ``before``
    and :func:`put_back_pipeline_state_cmd` as its ``undo``: a copy that fails then leaves the
    state where it was.  It tests nothing about the staged file: by then its copy is complete,
    and the staging directory may already be gone (a client that stopped waiting cleans up).
    It sets ``$k`` to where the state went (empty when nothing moved).
    """
    live = shlex.quote(f"{project_dir}/{PIPELINE_STATE_DIR}")
    kept = shlex.quote(f"{project_dir}/.dlt/pipelines.pre-restore-{stamp}")
    return (
        f"k= && if {{ [ -e {live} ] || [ -L {live} ]; }}; then"
        f' k={kept}; i=0; while [ -e "$k" ] || [ -L "$k" ]; do i=$((i+1)); k={kept}-$i; done;'
        f' {AS_SERVICE_USER} mv -f {live} "$k"; fi'
    )


def put_back_pipeline_state_cmd(project_dir: str) -> str:
    """Server shell step undoing :func:`set_aside_pipeline_state_cmd` in the same shell (``$k``).

    Only when the state was moved and nothing has taken its place since.
    """
    live = shlex.quote(f"{project_dir}/{PIPELINE_STATE_DIR}")
    return (
        f'if [ -n "${{k:-}}" ] && {{ [ -e "$k" ] || [ -L "$k" ]; }} &&'
        f' ! {{ [ -e {live} ] || [ -L {live} ]; }}; then {AS_SERVICE_USER} mv "$k" {live}; fi'
    )


def pipeline_state_moved_cmd(staging: str, project_dir: str, stamp: str) -> str:
    """Server shell test: true once the warehouse step went past the state move (or cannot tell).

    The staged warehouse is removed only after its rename, and the state is moved just before
    it: either sign means the restored warehouse and the moved state need the duplicates note.
    """
    staged = shlex.quote(f"{staging}/{WAREHOUSE_FILE}")
    kept = shlex.quote(f"{project_dir}/.dlt/pipelines.pre-restore-{stamp}")
    return (
        f"if [ ! -e {staged} ]; then exit 0; fi;"
        f' for k in {kept} {kept}-*; do if [ -e "$k" ] || [ -L "$k" ]; then exit 0; fi; done;'
        " exit 1"
    )
