"""dango/ingestion/pipeline_home.py

Where a project keeps its dlt pipeline folders (saved sync positions, waiting load packages):
``<project>/.dlt/pipelines``, so two projects on one computer never share one. An operator's
``DLT_DATA_DIR`` (the cloud server sets ``<project>/.dlt``) still decides instead.

Dango 1.0.14 and earlier kept these folders in dlt's machine-wide folder (``~/.dlt/pipelines``).
Whenever a project's own folder is missing, `adopt_machine_state()` creates it with copies of the
machine-wide pipeline folders that are this project's current position: the ``state.json`` says
the folder was created in this project folder (`made_by_project()`) AND its state is the newest one
this warehouse recorded for the pipeline (`_is_current()`; a newer state with a waiting package, a
failed load's, counts too). A folder left behind by an upgrade, a downgrade or an earlier project at
the same path fails that check and is not copied, so the sync starts fresh (no data) or is refused
(`missing_state_refusal()`). The copies are gathered in a temporary folder that is renamed into
place in one step: a kill leaves either no project folder (the next run copies again) or the whole
copy. The machine-wide folders are never changed or deleted (another project, or Dango 1.0.14
after a downgrade, may use them).

A local restore uses `adopt_for_restore()`: the warehouse it replaces may be unreadable (the
reason to restore), and then the folder is made empty instead (nothing copied, no position of it
matters; the restored data's next sync is refused or starts fresh).

`missing_state.missing_state_refusal()` stops a sync that would start from nothing while the
warehouse already holds the source's data. Dango never guesses a position.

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
    "NOTHING_COPIED_FOR_RESTORE",
    "WarehouseUnreadableError",
    "adopt_for_restore",
    "position_of_this_warehouse",
    "adopt_machine_state",
    "machine_pipelines_dir",
    "made_by_project",
    "operator_data_dir",
    "owns_pipeline_dir",
    "project_pipelines_dir",
]

MISSING_STATE_ERROR_TYPE = "sync_state_missing"

#: Written into ``<project>/.dlt/pipelines`` before it appears: the folder holds copies of
#: extracted rows and must never be committed to git.
GITIGNORE_TEXT = "# Dango: saved sync state and copies of extracted rows. Never commit them.\n*\n"

_ADOPTING = "pipelines.adopting-"

#: Printed by a local restore that replaces a warehouse it could not read (`adopt_for_restore`).
NOTHING_COPIED_FOR_RESTORE = (
    "The warehouse being replaced could not be read, so no saved sync position was copied from "
    "dlt's machine-wide folder. A source whose restored data needs one is refused at its next "
    "sync, with the way out."
)


class WarehouseUnreadableError(OSError):
    """The warehouse could not be read, so which machine-wide folders are current is unknown."""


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


def _read_state(folder: Path) -> dict[str, Any] | None:
    """The pipeline folder's ``state.json`` as a dict, or None (missing, unreadable, not a dict)."""
    try:
        state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _schema_in(con: Any, dataset: str) -> str | None:
    """The warehouse schema dlt writes *dataset* as (case ignored; dlt's snake_case naming)."""
    from dlt.common.normalizers.naming.snake_case import NamingConvention

    wanted = {dataset.casefold(), NamingConvention().normalize_identifier(dataset).casefold()}
    for (schema,) in con.execute("SELECT schema_name FROM information_schema.schemata").fetchall():
        if str(schema).casefold() in wanted:
            return str(schema)
    return None


def _newest_position(con: Any, dataset: str, pipeline_name: str) -> tuple[int, str] | None:
    """``(version, version_hash)`` of the newest state of *pipeline_name* this warehouse loaded.

    The same row dlt itself restores state from (``_dlt_pipeline_state`` joined to a completed
    ``_dlt_loads`` row, newest load first); None when the dataset or its state tables are missing.
    Raises on any other warehouse error.
    """
    schema = _schema_in(con, dataset)
    if schema is None:
        return None
    tables = {
        str(r[0])
        for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = ?", [schema]
        ).fetchall()
    }
    if not {"_dlt_pipeline_state", "_dlt_loads"} <= tables:
        return None
    quoted = '"' + schema.replace('"', '""') + '"'
    row = con.execute(
        f"SELECT s.version, s.version_hash FROM {quoted}._dlt_pipeline_state AS s "  # nosec B608
        f"JOIN {quoted}._dlt_loads AS l ON l.load_id = s._dlt_load_id "
        "WHERE s.pipeline_name = ? AND l.status = 0 ORDER BY l.load_id DESC LIMIT 1",
        [pipeline_name],
    ).fetchone()
    return (int(row[0]), str(row[1])) if row else None


def _has_waiting_package(folder: Path) -> bool:
    """True when the pipeline folder holds an extracted or normalized package not loaded yet."""
    for waiting in (folder / "normalize" / "extracted", folder / "load" / "normalized"):
        try:
            if any(waiting.iterdir()):
                return True
        except OSError:
            continue
    return False


def _is_current(con: Any, folder: Path) -> bool:
    """True when *folder*'s state is this warehouse's position of the pipeline.

    Its ``_version_hash`` is the newest one the warehouse loaded, or its version is newer and it
    holds a waiting package (a load that failed after the extract: its rows are in that package).
    A folder an upgrade, a downgrade or an earlier project at the same path left behind fails. A
    warehouse with no state of the pipeline (empty, cleaned, a new project) matches nothing.
    """
    state = _read_state(folder)
    if state is None:
        return False
    dataset = state.get("dataset_name")
    version, version_hash = state.get("_state_version"), state.get("_version_hash")
    if not isinstance(dataset, str) or not dataset or not isinstance(version, int):
        return False
    newest = _newest_position(con, dataset, folder.name)
    if newest is None:
        return False
    if version_hash == newest[1]:
        return True
    return version > newest[0] and _has_waiting_package(folder)


def _warehouse(project_root: Path) -> Any:
    """A read-only connection to the project's warehouse (None when there is no warehouse file).

    Raises ``OSError`` when it exists but cannot be opened.
    """
    path = Path(project_root) / "data" / "warehouse.duckdb"
    if not path.exists():
        return None
    try:
        import duckdb

        return duckdb.connect(str(path), read_only=True)
    except Exception as exc:
        raise WarehouseUnreadableError(_UNREADABLE) from exc


_UNREADABLE = (
    "the warehouse could not be read to check which saved sync positions in the machine-wide "
    "dlt folder are this project's current ones, so none was copied. Run the sync again when no "
    "other sync or tool is writing the warehouse."
)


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


def _current_machine_folders(project_root: Path, target: Path) -> list[Path]:
    """The machine-wide folders made in this project folder that hold this warehouse's position.

    Raises ``OSError`` when the warehouse cannot be read while there is a folder to check.
    """
    machine = machine_pipelines_dir()
    if not machine.is_dir() or _inside(machine, target) or _inside(target, machine):
        return []
    candidates = [
        entry
        for entry in sorted(machine.iterdir(), key=lambda p: p.name)
        if _adoptable(entry) and made_by_project(entry, project_root)
    ]
    if not candidates:
        return []
    con = _warehouse(project_root)
    if con is None:
        return []  # no warehouse: nothing to continue from, the sync starts fresh
    try:
        return [entry for entry in candidates if _is_current(con, entry)]
    except Exception as exc:
        raise WarehouseUnreadableError(_UNREADABLE) from exc
    finally:
        con.close()


def adopt_machine_state(project_root: Path, *, copy: bool = True) -> list[str]:
    """Create ``<project>/.dlt/pipelines`` when missing, with copies of this project's positions.

    Returns the names copied (empty when the folder already exists, ``DLT_DATA_DIR`` is set, or no
    machine-wide folder is this project's current position, `_current_machine_folders()`). The
    copies, each checked against its original, are gathered in
    ``.dlt/pipelines.adopting-<pid>-<token>`` and renamed into place in one step. Raises
    ``OSError`` when the copy fails, and `WarehouseUnreadableError` when the warehouse cannot be
    read: the project folder is then still absent (nothing half-made), and the caller must not
    sync, or the run would start from no state. Temporary copies a killed run left are removed
    once their process is gone. ``copy=False`` (a restore replacing a warehouse it could not read)
    makes the folder empty: with no state, a later sync of data is refused, never continued.
    """
    if operator_data_dir():
        return []
    target = project_pipelines_dir(project_root)
    dot_dlt = target.parent
    if target.is_dir():
        _remove_dead_copies(dot_dlt)
        _ensure_gitignore(target)
        return []
    current = _current_machine_folders(project_root, target) if copy else []
    dot_dlt.mkdir(parents=True, exist_ok=True)
    _remove_dead_copies(dot_dlt)
    temp = dot_dlt / f"{_ADOPTING}{os.getpid()}-{secrets.token_hex(4)}"
    temp.mkdir(mode=0o700)
    copied: list[str] = []
    try:
        # First, so that not even a half-made copy can be committed to git
        (temp / ".gitignore").write_text(GITIGNORE_TEXT, encoding="utf-8", newline="\n")
        os.chmod(temp, 0o700)
        for entry in current:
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


def position_of_this_warehouse(project_root: Path, folder: Path) -> bool:
    """True when *folder* holds this warehouse's newest position of the pipeline (False: unknown)."""
    try:
        con = _warehouse(project_root)
    except OSError:
        return False
    if con is None:
        return False
    try:
        return _is_current(con, folder)
    except Exception:
        return False
    finally:
        con.close()


def adopt_for_restore(project_root: Path) -> bool:
    """`adopt_machine_state()` before a local restore replaces the warehouse.

    Returns False when the warehouse could not be read: it is being replaced, so no position of it
    matters, and ``.dlt/pipelines`` is made empty instead (a later sync of the restored data has no
    position: refused, or a fresh start when there is no data; never continued from a 1.0.14 one).
    Raises ``OSError`` for any other failure (the restore then stops before changing a file).
    """
    try:
        adopt_machine_state(project_root)
    except WarehouseUnreadableError:
        adopt_machine_state(project_root, copy=False)
        return False
    return True
