"""dango/platform/cloud/restore_pipeline_state.py

What a restore does about dlt's local pipeline state: reset it (local restore, and the server's
shell steps) and warn (all restores). Also the server's unfinished-restore marker: written before a
server restore changes the first project file, removed after its last step, read by every sync
(refused while it exists) and by ``dango remote status``.
"""

from __future__ import annotations

import json
import shlex
import time
from pathlib import Path
from typing import Any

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


def _marker_path(project_dir: str) -> str:
    from dango.utils.restore_marker import MARKER

    return f"{project_dir}/{MARKER}"


def restore_marker_cmd(project_dir: str, archive: str, safety: str | None) -> str:
    """Server shell step writing the unfinished-restore marker (``"server": true``).

    Written as the service user (who owns the project tree, so root never writes through a link
    planted there), to a temporary file renamed into place: a full disk or a kill leaves either
    no marker or the whole one. Run it after the services are stopped and before the first
    project file changes; a failure stops the restore with nothing changed.
    """
    marker = _marker_path(project_dir)
    record = {"archive": str(archive), "safety": str(safety) if safety else None}
    content = json.dumps({**record, "pipelines": [], "server": True})
    script = (
        'umask 022 && mkdir -p "$1" && t=$(mktemp "$2.XXXXXX") && '
        '{ printf "%s" "$3" > "$t" && mv -f "$t" "$2"; } || { rm -f "$t"; exit 1; }'
    )
    state_dir = marker.rsplit("/", 1)[0]
    return (
        f"{AS_SERVICE_USER} sh -c {shlex.quote(script)} sh "
        f"{shlex.quote(state_dir)} {shlex.quote(marker)} {shlex.quote(content)}"
    )


def clear_restore_marker_cmd(project_dir: str) -> str:
    """Server shell step removing the marker, after the restore's last step succeeded."""
    return f"{AS_SERVICE_USER} rm -f {shlex.quote(_marker_path(project_dir))}"


def marker_left_warning(project_dir: str) -> str:
    """Warning of a restore that completed but could not remove its marker."""
    return (
        "The restore completed, but its unfinished-restore marker could not be removed, so syncs "
        f"on the server are refused until it is deleted: {_marker_path(project_dir)}"
    )


def server_restore_notice(ssh: Any, project_dir: str) -> str | None:
    """What an unfinished server restore means (``None`` when its marker is not there).

    Read over SSH as the service user. The answer counts only when it starts with
    :data:`_MARKER_FOUND` (the marker exists); a marker that cannot be read or parsed still counts.
    """
    from dango.utils.restore_marker import server_restore_text

    path = _marker_path(project_dir)
    marker = shlex.quote(path)
    result = ssh.exec_command(
        f"if [ -e {marker} ] || [ -L {marker} ]; then echo {_MARKER_FOUND};"
        f" {AS_SERVICE_USER} cat {marker}; fi"
    )
    stdout = result.stdout if isinstance(result.stdout, str) else ""
    found, _, text = stdout.partition("\n")
    if found.strip() != _MARKER_FOUND:
        return None
    try:
        content = json.loads(text)
    except ValueError:
        content = {}
    return server_restore_text(content if isinstance(content, dict) else {}, path)


#: First line of :func:`server_restore_notice`'s answer when the marker exists.
_MARKER_FOUND = "DANGO-RESTORE-UNFINISHED"
