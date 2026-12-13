"""dango/ingestion/pipeline_home.py

Where a project keeps its dlt pipeline folders (saved sync positions, waiting load packages):
``<project>/.dlt/pipelines``, so two projects on one computer never share one. An operator's
``DLT_DATA_DIR`` (the cloud server sets ``<project>/.dlt``) still decides instead.

Dango 1.0.14 and earlier kept these folders in dlt's machine-wide folder (``~/.dlt/pipelines``).
The first time a project needs its own folder, `adopt_machine_state()` copies there every
machine-wide pipeline folder whose ``state.json`` says it was created in this project folder
(`made_by_project()`), into a temporary folder that is renamed into place in one step: a kill
leaves either no project folder (the next run copies again) or the whole copy. The machine-wide
folders are never changed or deleted (another project, or Dango 1.0.14 after a downgrade, may use
them). Once ``<project>/.dlt/pipelines`` exists nothing is copied again, so a folder removed later
(``dango db clean``, a restore) is never brought back from a stale machine-wide copy.

`missing_state_refusal()` stops a sync that would start from nothing while the warehouse already
holds the source's data (a copied or moved project, a position made by another project folder,
a deleted folder): it would load rows already there a second time. Dango never guesses a position.

Local code: Windows, macOS, Linux, and cloud servers.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
from pathlib import Path
from typing import Any

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "MISSING_STATE_ERROR_TYPE",
    "adopt_machine_state",
    "machine_pipelines_dir",
    "made_by_project",
    "missing_state_refusal",
    "operator_data_dir",
    "owns_pipeline_dir",
    "project_pipelines_dir",
]

MISSING_STATE_ERROR_TYPE = "sync_state_missing"

#: Written into ``<project>/.dlt/pipelines`` before it appears: the folder holds copies of
#: extracted rows and must never be committed to git.
GITIGNORE_TEXT = "# Dango: saved sync state and copies of extracted rows. Never commit them.\n*\n"

_ADOPTING = "pipelines.adopting-"


def operator_data_dir() -> bool:
    """True when ``DLT_DATA_DIR`` is set: then it, not the project, decides where state lives."""
    return bool(os.environ.get("DLT_DATA_DIR"))


def machine_pipelines_dir() -> Path:
    """dlt's own pipelines folder (``DLT_DATA_DIR``, ``XDG_DATA_HOME`` or ``~/.dlt``)."""
    from dlt.common.pipeline import get_dlt_pipelines_dir

    return Path(get_dlt_pipelines_dir())


def project_pipelines_dir(project_root: Path) -> Path:
    """Where this project's pipeline folders live (no side effect; see `adopt_machine_state`)."""
    if operator_data_dir():
        return machine_pipelines_dir()
    return Path(project_root) / ".dlt" / "pipelines"


def made_by_project(pipeline_dir: Path, project_root: Path) -> bool:
    """True only when ``state.json`` says the directory was created in *project_root*.

    dlt records the working directory of the process that created the pipeline in
    ``_local.initial_cwd``; Dango creates its pipelines from the project root. The two folders are
    compared with ``os.path.samefile`` (symlinks, case and trailing separators on macOS and Windows,
    drive letters), which needs both to exist: a project folder that was moved or deleted since is
    "not this one". A missing or unreadable file, or anything unexpected in it, is False.
    """
    try:
        text = (pipeline_dir / "state.json").read_text(encoding="utf-8")
        cwd = json.loads(text)["_local"]["initial_cwd"]
        return isinstance(cwd, str) and bool(cwd) and os.path.samefile(cwd, project_root)
    except Exception:
        return False


def _inside(path: Path, root: Path) -> bool:
    """True when *path* (links followed) is the folder *root* or below it.

    Each existing folder from *path* up is compared with ``os.path.samefile``, so letter case
    (macOS, Windows), links, ``8.3`` short names and drive letters do not matter. False when
    *root* does not exist or nothing can be compared.
    """
    try:
        current = Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    for candidate in (current, *current.parents):
        try:
            if os.path.samefile(candidate, root):
                return True
        except OSError:  # a folder that does not exist (yet), or no longer
            continue
    return False


def owns_pipeline_dir(folder: Path, project_root: Path) -> bool:
    """True when the pipeline *folder* is this project's to delete or rewrite.

    Proof is either its place (its pipelines folder lies inside the project, as
    ``<project>/.dlt/pipelines`` and the server's ``DLT_DATA_DIR`` do) or, for a folder anywhere
    else (an operator's shared ``DLT_DATA_DIR``), `made_by_project()`.
    """
    return _inside(Path(folder).parent, project_root) or made_by_project(Path(folder), project_root)


def _adoptable(entry: Path) -> bool:
    """A machine-wide entry that is a pipeline folder: not a link, a state backup or a set-aside."""
    from dango.utils.safe_names import contained_child, reject_backup_shaped_name

    name = entry.name
    try:
        contained_child(entry.parent, name, "pipeline name")
        reject_backup_shaped_name(name, "pipeline name")
    except ValueError:
        return False
    if name.startswith(".") or ".pre-restore-" in name:
        return False
    return entry.is_dir() and not entry.is_symlink()


def _copy_checked(source: Path, target: Path) -> None:
    """Copy one pipeline folder; raise ``OSError`` unless the copy's ``state.json`` is the same."""
    shutil.copytree(source, target, symlinks=True)
    original = (source / "state.json").read_bytes()
    if (target / "state.json").read_bytes() != original:
        raise OSError(f"the saved state of '{source.name}' changed while it was copied")


def _remove_dead_copies(dot_dlt: Path) -> None:
    """Remove the temporary copies a killed run left (their process is gone). Best effort."""
    from dango.utils.process import pid_alive

    for leftover in dot_dlt.glob(f"{_ADOPTING}*"):
        try:
            pid = int(leftover.name[len(_ADOPTING) :].split("-", 1)[0])
        except ValueError:
            continue
        if pid != os.getpid() and not pid_alive(pid):
            shutil.rmtree(leftover, ignore_errors=True)


def _ensure_gitignore(folder: Path) -> None:
    """Put the ``*`` ignore file back in *folder* when it is missing (best effort)."""
    marker = folder / ".gitignore"
    if marker.exists():
        return
    try:
        marker.write_text(GITIGNORE_TEXT, encoding="utf-8", newline="\n")
    except OSError as exc:
        logger.debug("pipelines_gitignore_not_written", error_type=type(exc).__name__)


def adopt_machine_state(project_root: Path) -> list[str]:
    """Create ``<project>/.dlt/pipelines`` once, with copies of this project's 1.0.14 folders.

    Returns the names copied (empty when the folder already exists, ``DLT_DATA_DIR`` is set, or
    nothing in the machine-wide folder was made here). Only folders whose ``state.json`` names this
    project folder are copied, each checked against its original; they are gathered in
    ``.dlt/pipelines.adopting-<pid>-<token>`` and renamed into place in one step. Raises
    ``OSError`` when the copy fails: the project folder is then still absent (nothing half-made),
    and the caller must not sync, or the run would start from no state.
    """
    if operator_data_dir():
        return []
    target = project_pipelines_dir(project_root)
    if target.is_dir():
        _ensure_gitignore(target)
        return []
    machine = machine_pipelines_dir()
    dot_dlt = target.parent
    dot_dlt.mkdir(parents=True, exist_ok=True)
    _remove_dead_copies(dot_dlt)
    temp = dot_dlt / f"{_ADOPTING}{os.getpid()}-{secrets.token_hex(4)}"
    temp.mkdir(mode=0o700)
    copied: list[str] = []
    try:
        # First, so that not even a half-made copy can be committed to git
        (temp / ".gitignore").write_text(GITIGNORE_TEXT, encoding="utf-8", newline="\n")
        os.chmod(temp, 0o700)
        if machine.is_dir() and not _inside(machine, target) and not _inside(target, machine):
            for entry in sorted(machine.iterdir(), key=lambda p: p.name):
                if _adoptable(entry) and made_by_project(entry, project_root):
                    _copy_checked(entry, temp / entry.name)
                    copied.append(entry.name)
        try:
            os.rename(temp, target)
        except OSError:
            if not target.is_dir():
                raise
            # Another process made it first from the same folders; use that one.
            shutil.rmtree(temp, ignore_errors=True)
            return []
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    if copied:
        logger.info("pipeline_state_adopted", count=len(copied))
    return copied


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

    None when ``DLT_DATA_DIR`` is set (the operator's folder, as before), the folder exists, every
    selected resource replaces its table, a restore set the folder aside (``<name>.pre-restore-*``:
    the restore's own duplicate-rows warning applies), or the warehouse holds none of this
    source's data. Otherwise the text names the way out (``--full-refresh``) and, when a
    machine-wide folder of that name exists, how to bring it in by hand.
    """
    from dango.config.loader import ConfigLoader
    from dango.config.source_datasets import schemas_of

    if operator_data_dir():
        return None
    pipelines = project_pipelines_dir(project_root)
    folder = pipelines / pipeline_name
    if folder.exists() or _replace_only(source, uses_replace_mode):
        return None
    if any(p.name.startswith(f"{pipeline_name}.pre-restore-") for p in _entries(pipelines)):
        return None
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
    held = _holds_data(duckdb_path, schemas, pipeline_name, shared)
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
        f"{machine_pipelines_dir()}), or when it was deleted. To reload '{name}' from the start, "
        f"replacing its tables: dango sync {name} --full-refresh (rows the source no longer "
        f"returns are lost)."
    )
    machine = machine_pipelines_dir() / pipeline_name
    if machine.is_dir():
        text += (
            f" If {machine} is this project's own position (made before the folder was moved), "
            f"copy that folder to {folder} and sync again."
        )
    return text


def _entries(folder: Path) -> list[Path]:
    try:
        return list(folder.iterdir())
    except OSError:
        return []
