"""dango/ingestion/stale_state.py

Whether this project's saved sync position of a pipeline (``<project>/.dlt/pipelines/<name>``) is
still the one its warehouse last loaded, when dlt's machine-wide folder of the same name
(``~/.dlt/pipelines/<name>``, where Dango 1.0.14 keeps it) was changed after it (V3-1).

After an upgrade the project folder is a copy of the machine-wide one. A downgrade to 1.0.14 syncs
from (and saves to) the machine-wide folder again; on the way back the project folder is then
older than what the warehouse holds, and continuing from it loads rows a second time. Which one is
current is decided by the warehouse, never by ``_state_version`` (the two lines of states count up
separately): the state whose ``_version_hash`` is the newest ``_dlt_pipeline_state`` row joined to a
completed ``_dlt_loads`` row (`pipeline_home._newest_position()`, the rule adoption uses).

`check_saved_position()` costs two ``stat`` calls and one listing of ``.dlt`` in the common case;
the warehouse is read only when the machine-wide ``state.json`` is newer than the project's. Then:
the project folder is kept when it is current (or holds a waiting package of a newer state); the
machine-wide one is copied in when it is current and usable (a real folder whose ``state.json``
is a readable regular file naming this project folder; the old project folder is kept, not
deleted); otherwise the sync is refused with the way out (``--full-refresh``), also when the
machine-wide folder cannot be used (another project's, a link, unreadable), unless every selected
resource replaces its table or merges on a key, or the warehouse holds no position of the pipeline.
A copy that fails is a refusal that says so.

A staged ``--full-refresh`` writes no state row into the warehouse, so after it the project's
position is not one the warehouse loaded until the next plain sync. The refresh therefore records,
in the pipeline's own folder (``dango_full_refresh.json``: it goes with the folder when a restore
moves it aside, a copy of the project takes it along), the ``_version_hash`` it saved and the
warehouse's newest load of the dataset (`forget_full_refresh()` before the swap,
`warehouse_mark()`, `record_full_refresh()` after the save). The project folder counts as current
while it still holds that state and the warehouse loaded nothing after it; any other value (a link,
garbage, another state or load) counts for nothing, so the check is the same as without a record.

The copy is made in ``.dlt/pipelines.replacing-<pid>-<token>`` (``new/<name>``, checked against its
original), the old folder is renamed to ``old/<name>`` beside it, the copy is renamed into place and
the work folder is renamed to ``.dlt/pipelines.replaced-<stamp>-<token>`` (the kept old folder). An
error or interrupt puts the old folder back; a kill leaves a work folder that a later sync finishes
(the copy into place when the project folder is missing) once its process is gone. Off with an
operator's ``DLT_DATA_DIR`` (the server's ``<project>/.dlt``: one folder, nothing to compare).

Local code: Windows, macOS, Linux.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dango.ingestion.pipeline_home import (
    GITIGNORE_TEXT,
    _adoptable,
    _copy_checked,
    _has_waiting_package,
    _inside,
    _newest_position,
    _schema_in,
    _warehouse,
    machine_pipelines_dir,
    operator_data_dir,
    project_pipelines_dir,
)
from dango.logging import get_logger
from dango.utils.atomic_files import write_text_atomic

logger = get_logger(__name__)

__all__ = [
    "FULL_REFRESH_RECORD",
    "STALE_STATE_ERROR_TYPE",
    "StaleCheck",
    "check_saved_position",
    "forget_full_refresh",
    "record_full_refresh",
    "warehouse_mark",
]

STALE_STATE_ERROR_TYPE = "sync_state_stale"

_REPLACING = "pipelines.replacing-"
_REPLACED = "pipelines.replaced-"

#: A machine-wide ``state.json`` larger than this is not read (never copied in). The project's own
#: is read whatever its size: dlt reads it for the sync anyway.
MAX_STATE_BYTES = 64 * 1024 * 1024

#: In the pipeline's own folder: what the last staged full refresh saved (see the module docstring).
FULL_REFRESH_RECORD = "dango_full_refresh.json"
_MAX_RECORD_BYTES = 4096


@dataclass(frozen=True)
class StaleCheck:
    """What `check_saved_position()` found: a note to print, or a refusal (the sync must not run)."""

    note: str | None = None
    refusal: str | None = None


def _changed_after(machine_state: Path, project_state: Path) -> bool:
    """True when the machine-wide ``state.json`` was written after the project's (two ``stat``).

    A copy keeps its original's time, so an adopted folder compares equal until either changes.
    False when either is missing or cannot be read (nothing to compare).
    """
    try:
        return os.stat(machine_state).st_mtime_ns > os.stat(project_state).st_mtime_ns
    except (OSError, ValueError):
        return False


def _state(folder: Path, limit: int | None = None) -> dict[str, Any] | None:
    """*folder*'s ``state.json`` when it is a regular file (at most *limit* bytes) holding a dict."""
    return _json_dict(folder / "state.json", limit)


def _json_dict(path: Path, limit: int | None) -> dict[str, Any] | None:
    """*path* when it is a regular file (never a link; at most *limit* bytes) holding a dict."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or (limit is not None and info.st_size > limit):
            return None
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _made_in(state: dict[str, Any], project_root: Path) -> bool:
    """True when the state says its folder was created in *project_root* (`made_by_project`)."""
    try:
        cwd = state["_local"]["initial_cwd"]
        return isinstance(cwd, str) and bool(cwd) and os.path.samefile(cwd, project_root)
    except Exception:
        return False


def _newest_of(con: Any, state: dict[str, Any] | None, name: str) -> tuple[int, str] | None:
    """The warehouse's newest position of *name* in the dataset *state* names (None: none)."""
    dataset = state.get("dataset_name") if state else None
    if not isinstance(dataset, str) or not dataset:
        return None
    return _newest_position(con, dataset, name)


def _is_newest(state: dict[str, Any] | None, newest: tuple[int, str] | None) -> bool:
    return bool(state and newest and state.get("_version_hash") == newest[1])


def _newer_with_package(
    state: dict[str, Any] | None, newest: tuple[int, str] | None, folder: Path
) -> bool:
    """A newer state beside a waiting package (a failed load's): its rows are in that package."""
    version = state.get("_state_version") if state else None
    return (
        newest is not None
        and isinstance(version, int)
        and not isinstance(version, bool)
        and version > newest[0]
        and _has_waiting_package(folder)
    )


def _newest_load(con: Any, dataset: str) -> str | None:
    """The newest ``load_id`` in *dataset*'s ``_dlt_loads`` (any status); None when it has none.

    Raises on a warehouse error.
    """
    schema = _schema_in(con, dataset)
    if schema is None:
        return None
    found = con.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND table_name = ?",
        [schema, "_dlt_loads"],
    ).fetchone()
    if found is None:
        return None
    quoted = '"' + schema.replace('"', '""') + '"'
    row = con.execute(
        f"SELECT load_id FROM {quoted}._dlt_loads ORDER BY load_id DESC LIMIT 1"  # nosec B608
    ).fetchone()
    return str(row[0]) if row else None


def warehouse_mark(con: Any, dataset: str) -> dict[str, Any] | None:
    """What a staged full refresh records of the warehouse, read before its swap (it adds no
    load): ``{"load": newest load id or None}``, or None when it cannot be read. Never raises."""
    try:
        return {"load": _newest_load(con, dataset)}
    except Exception:
        logger.warning("full_refresh_mark_unreadable", dataset=dataset, exc_info=True)
        return None


def forget_full_refresh(folder: Path) -> None:
    """Remove *folder*'s full-refresh record (a link is removed, never followed). Best effort:
    called before a refresh swaps, so a refresh that then fails to save never leaves an older
    record beside the state it did not replace."""
    with contextlib.suppress(OSError):
        os.unlink(folder / FULL_REFRESH_RECORD)


def record_full_refresh(folder: Path, mark: dict[str, Any] | None) -> None:
    """Record that a staged full refresh saved *folder*'s current state (*mark*: `warehouse_mark()`
    from before its swap; nothing is recorded without one). Never raises: without a record the
    check only works as it did before (one more refresh may be asked for)."""
    state = _state(folder)
    version_hash = state.get("_version_hash") if state else None
    if mark is None or not isinstance(version_hash, str) or not version_hash:
        return
    forget_full_refresh(folder)  # a link placed meanwhile is replaced, not written through
    try:
        write_text_atomic(folder / FULL_REFRESH_RECORD, json.dumps({"state": version_hash, **mark}))
    except OSError:
        logger.warning("full_refresh_record_not_written", folder=str(folder), exc_info=True)


def _refreshed_and_untouched(con: Any, folder: Path, mine: dict[str, Any] | None) -> bool:
    """True when a staged full refresh saved *mine* (the record names its ``_version_hash``) and
    the warehouse has loaded nothing after it (its newest load is still the recorded one)."""
    record = _json_dict(folder / FULL_REFRESH_RECORD, _MAX_RECORD_BYTES)
    if record is None or mine is None or "load" not in record:
        return False
    recorded, load = record.get("state"), record["load"]
    dataset = mine.get("dataset_name")
    if not isinstance(recorded, str) or recorded != mine.get("_version_hash"):
        return False
    if (load is not None and not isinstance(load, str)) or not isinstance(dataset, str):
        return False
    return bool(dataset) and _newest_load(con, dataset) == load


def _verdict(con: Any, folder: Path, machine: Path | None, name: str) -> str:
    """``keep``, ``machine`` (copy it in), ``neither`` (refuse) or ``unknown`` (no position).

    *machine* is None when the machine-wide folder cannot be used (a link, unreadable, or made in
    another project folder): it is never copied in, but the project folder is still checked.
    """
    mine = _state(folder)
    theirs = _state(machine, MAX_STATE_BYTES) if machine is not None else None
    my_newest, their_newest = _newest_of(con, mine, name), _newest_of(con, theirs, name)
    if _is_newest(mine, my_newest) or _refreshed_and_untouched(con, folder, mine):
        return "keep"  # the record before the machine-wide one: a refresh wrote no state row
    if _is_newest(theirs, their_newest):
        return "machine"  # checked before the waiting-package rule: versions of two lines differ
    if _newer_with_package(mine, my_newest, folder):
        return "keep"
    if my_newest is None and their_newest is None:
        return "unknown"
    return "neither"


def _dead(work: Path) -> bool:
    """True when the process that made *work* (``pipelines.replacing-<pid>-<token>``) is gone."""
    from dango.utils.process import pid_alive

    try:
        pid = int(work.name[len(_REPLACING) :].split("-", 1)[0])
    except ValueError:
        return False
    return pid != os.getpid() and not pid_alive(pid)


def _kept_name(dot_dlt: Path, token: str) -> Path:
    return dot_dlt / f"{_REPLACED}{time.strftime('%Y%m%d-%H%M%S')}-{token}"


def _settle(work: Path, name: str) -> Path | None:
    """End a work folder: keep it as ``pipelines.replaced-*`` when it holds an old folder, else
    remove it. Returns the kept old folder, or None. Best effort."""
    old = work / "old" / name
    if not old.exists():
        shutil.rmtree(work, ignore_errors=True)
        return None
    shutil.rmtree(work / "new", ignore_errors=True)
    token = work.name.rsplit("-", 1)[-1]
    kept = _kept_name(work.parent, token)
    try:
        os.rename(work, kept)
    except OSError:
        return old
    return kept / "old" / name


def _finish_killed(dot_dlt: Path, folder: Path, name: str) -> bool:
    """Finish the work folders killed replacements left (their process is gone). True when one of
    *name* put its copy in place (killed between the two renames: the project folder missing).

    A work folder holding an old folder is kept as ``pipelines.replaced-*``; one holding no old
    folder (killed before it was moved: only a copy) is removed. Another pipeline's old folder is
    left for that pipeline's sync.
    """
    placed = False
    for work in sorted(dot_dlt.glob(f"{_REPLACING}*")):
        if work.is_symlink() or not work.is_dir() or not _dead(work):
            continue  # a link or a file named like one is never ours; a live one is in progress
        new, old = work / "new" / name, work / "old" / name
        if old.exists():
            if not os.path.lexists(folder) and new.is_dir():
                try:
                    os.rename(new, folder)
                    placed = True
                except OSError:
                    continue  # stays for the next sync
            _settle(work, name)
        elif not _entries(work / "old"):
            shutil.rmtree(work, ignore_errors=True)
    return placed


def _entries(folder: Path) -> list[Path]:
    try:
        return list(folder.iterdir())
    except OSError:
        return []


def _replace(machine: Path, folder: Path, name: str) -> Path | None:
    """Put a checked copy of *machine* in place of *folder*; return where the old one is kept.

    An error or interrupt puts the old folder back (when that fails too, the work folder stays and
    a later sync finishes the replacement). Raises ``OSError`` when the copy cannot be made.
    """
    dot_dlt = folder.parent.parent
    token = secrets.token_hex(4)
    work = dot_dlt / f"{_REPLACING}{os.getpid()}-{token}"
    work.mkdir(mode=0o700)
    old = work / "old" / name
    try:
        (work / ".gitignore").write_text(GITIGNORE_TEXT, encoding="utf-8", newline="\n")
        (work / "new").mkdir()
        (work / "old").mkdir()
        _copy_checked(machine, work / "new" / name)
        try:
            os.rename(folder, old)
        except FileNotFoundError:
            pass  # another sync of this pipeline moved it first; its copy or ours goes in
        try:
            os.rename(work / "new" / name, folder)
        except OSError:
            if not folder.is_dir():
                raise
            # Another sync put the same copy in place first; use that one
    except BaseException:
        if old.exists() and not os.path.lexists(folder):
            with contextlib.suppress(OSError):  # else the work folder stays for a later sync
                os.rename(old, folder)
        if not old.exists():
            shutil.rmtree(work, ignore_errors=True)
        raise
    return _settle(work, name)


def _unreadable_text(name: str, folder: Path, machine: Path) -> str:
    return (
        f"'{name}' was not synced: its saved sync position ({folder}) may be out of date, because "
        f"{machine} was changed after it (Dango before 1.0.15 keeps its positions there, for "
        f"example after a downgrade), and the warehouse could not be read to check which one it "
        f"last loaded, usually because another sync, a dbt run or a tool is writing it. This is "
        f"temporary and nothing was changed: run the sync again once that has finished."
    )


def _neither_text(name: str, folder: Path, machine: Path, usable: bool) -> str:
    if usable:
        what = (
            f"neither this project's saved sync position ({folder}) nor the one in {machine}, "
            f"which was changed after it (Dango before 1.0.15 keeps its positions there, for "
            f"example after a downgrade), is the position the warehouse last loaded. Continuing "
            f"from either"
        )
    else:
        what = (
            f"this project's saved sync position ({folder}) is not the one the warehouse last "
            f"loaded, and {machine}, which was changed after it (Dango before 1.0.15 keeps its "
            f"positions there, for example after a downgrade), cannot be used in its place: it "
            f"was made in another project folder, is a link, or cannot be read. Continuing from "
            f"this project's position"
        )
    return (
        f"'{name}' was not synced: {what} could load rows a second time or skip rows. To reload "
        f"'{name}' from the start, replacing its tables: dango sync {name} --full-refresh (rows "
        f"the source no longer returns are lost)."
    )


def _copy_failed_text(name: str, folder: Path, machine: Path, exc: OSError) -> str:
    reason = exc.strerror or type(exc).__name__
    if (folder / "state.json").is_file():
        done = "nothing was changed. Run the sync again."
    else:
        done = (
            f"this project's older position is kept beside it in {folder.parent.parent} "
            f"(pipelines.replacing-*), and the next sync finishes the copy. Run the sync again."
        )
    return (
        f"'{name}' was not synced: the saved sync position the warehouse last loaded is in "
        f"{machine}, and it could not be copied into .dlt/pipelines ({reason}); {done}"
    )


def _replaced_text(name: str, machine: Path, kept: Path | None) -> str:
    where = f"; this project's older one was moved to {kept}" if kept is not None else ""
    return (
        f"'{name}': continuing from the saved sync position in {machine}: it is the one the "
        f"warehouse last loaded (Dango before 1.0.15 synced with it after this project's own "
        f"position was saved, for example after a downgrade){where}. It was copied into "
        f".dlt/pipelines; the folder in {machine.parent} is left as it was."
    )


def check_saved_position(
    project_root: Path,
    source_name: str,
    pipeline_name: str,
    safe_without_state: Callable[[], bool],
) -> StaleCheck:
    """Make sure a plain sync of *pipeline_name* continues from the warehouse's current position.

    Returns an empty `StaleCheck` in the common case (no machine-wide folder, or one not changed
    after the project's). *safe_without_state* (every selected resource replaces its table or
    merges on a key) is asked only when the warehouse would be read: then no position can load a
    row twice and nothing is checked. A copy that fails is a refusal saying so (nothing changed, or
    the next sync finishes it).
    """
    from dango.utils.safe_names import contained_child

    if operator_data_dir():
        return StaleCheck()
    pipelines = project_pipelines_dir(project_root)
    try:
        folder = contained_child(pipelines, pipeline_name, "pipeline name")
    except ValueError:
        return StaleCheck()  # refused where the folder is made (`_checked_pipeline_dir`)
    machine = machine_pipelines_dir() / pipeline_name
    dot_dlt = pipelines.parent
    placed = _finish_killed(dot_dlt, folder, pipeline_name) if dot_dlt.is_dir() else False
    if placed:
        logger.info("stale_state_replacement_finished", pipeline=pipeline_name)
    if not _changed_after(machine / "state.json", folder / "state.json"):
        if placed:
            return StaleCheck(note=_replaced_text(source_name, machine, None))
        return StaleCheck()
    if _inside(machine, pipelines) or _inside(pipelines, machine):
        return StaleCheck()  # one folder (an unusual dlt data dir): nothing to compare
    if safe_without_state():
        return StaleCheck()
    # Only copying it in needs a usable machine-wide folder: the project folder is checked anyway,
    # since the gate has just shown it may be older than what the warehouse holds
    theirs = _state(machine, MAX_STATE_BYTES) if _adoptable(machine) else None
    usable = theirs is not None and _made_in(theirs, project_root)
    try:
        con = _warehouse(project_root)
    except OSError:
        return StaleCheck(refusal=_unreadable_text(source_name, folder, machine))
    if con is None:
        return StaleCheck()  # no warehouse: nothing to load twice
    try:
        verdict = _verdict(con, folder, machine if usable else None, pipeline_name)
    except Exception:
        return StaleCheck(refusal=_unreadable_text(source_name, folder, machine))
    finally:
        con.close()
    logger.info("stale_state_checked", pipeline=pipeline_name, verdict=verdict, usable=usable)
    if verdict == "neither":
        return StaleCheck(refusal=_neither_text(source_name, folder, machine, usable))
    if verdict != "machine":
        return StaleCheck()
    try:
        kept = _replace(machine, folder, pipeline_name)
    except OSError as exc:
        return StaleCheck(refusal=_copy_failed_text(source_name, folder, machine, exc))
    return StaleCheck(note=_replaced_text(source_name, machine, kept))
