"""dango/ingestion/undo_run.py

Undoing a dlt run that was refused after it extracted: put the old pipeline state back and delete
this run's packages, in a way a kill (or a Windows lock) cannot turn into lost or doubled rows.

The two steps must both happen: with the old state back but the package kept, the next run loads the
package and then extracts the same rows again from the old cursor. So the undo is written down first
(``undo.json``, this run's load ids, in the state backup folder) and every step can be repeated. The
next sync finishes an undo it finds written down, before it makes its own backup. A backup folder
without ``undo.json`` (a 1.0.14 leftover, or one kept on purpose) is never touched here.

Local code: Windows, macOS, Linux (no rename over an open file, no POSIX-only calls).
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

MARKER = "undo.json"
_TMP = ".undo-tmp"
NEW_STATE = "new"  # the state of the run being undone, kept in the backup until the undo is done
# dlt's load ids are timestamps. Only such names are ever passed on to a delete: a marker that was
# changed by hand must not make a delete reach outside the pipeline's own packages.
_LOAD_ID = re.compile(r"\d{1,20}(\.\d{1,12})?")


def write_marker(backup_dir: Path, load_ids: frozenset[str]) -> None:
    """Write ``undo.json`` atomically (a kill leaves the whole file or none). Raises ``OSError``."""
    target = backup_dir / MARKER
    temp = backup_dir / (MARKER + _TMP)
    with open(temp, "w", encoding="utf-8", newline="\n") as handle:
        json.dump({"load_ids": sorted(load_ids)}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, target)


def read_marker(backup_dir: Path) -> frozenset[str]:
    """The load ids of a written-down undo. ``ValueError`` when the file is not one of ours."""
    try:
        data = json.loads((backup_dir / MARKER).read_text(encoding="utf-8"))
        ids = data["load_ids"]
        if not isinstance(ids, list) or not all(
            isinstance(i, str) and _LOAD_ID.fullmatch(i) for i in ids
        ):
            raise ValueError("not a list of load ids")
        return frozenset(ids)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"{MARKER} cannot be read ({type(exc).__name__})") from None


def interrupted_undos(pipelines_dir: Path, pipeline_name: str) -> list[Path]:
    """The state backup folders of *pipeline_name* that hold ``undo.json``, oldest first."""
    name = re.compile(re.escape(pipeline_name) + r"_backup_\d{8}_\d{6}")
    try:
        found = [
            p
            for p in pipelines_dir.iterdir()
            if name.fullmatch(p.name)
            and p.is_dir()
            and not p.is_symlink()
            and (p / MARKER).is_file()
        ]
    except OSError:
        return []
    return sorted(found)


def _copy_over(src: Path, dst: Path) -> None:
    """Copy one file over *dst* without a moment where *dst* is missing."""
    temp = dst.with_name(dst.name + _TMP)
    shutil.copy2(src, temp)
    os.replace(temp, dst)


def put_back_state(backup_dir: Path, pipeline_dir: Path) -> None:
    """Put back what the backup holds (``state.json``, ``schemas/``), never ``undo.json``.

    Repeatable: files are written over, and ``schemas/`` ends equal to the backup's. The package
    folders (``load/``, ``normalize/``) are not touched.
    """
    pipeline_dir.mkdir(parents=True, exist_ok=True)
    for entry in backup_dir.iterdir():
        if entry.name.startswith(MARKER) or entry.name == NEW_STATE:
            continue
        target = pipeline_dir / entry.name
        if not entry.is_dir():
            _copy_over(entry, target)
            continue
        target.mkdir(exist_ok=True)
        for item in entry.iterdir():
            if item.is_dir():
                shutil.copytree(item, target / item.name, dirs_exist_ok=True)
            else:
                _copy_over(item, target / item.name)
        wanted = {item.name for item in entry.iterdir()}
        for extra in target.iterdir():
            if extra.name not in wanted and extra.is_file():
                extra.unlink()


def remove_marker(backup_dir: Path) -> None:
    """Remove ``undo.json`` (the undo is complete). Raises ``OSError``, e.g. a Windows lock."""
    os.remove(backup_dir / MARKER)


def keep_new_state(backup_dir: Path, pipeline_dir: Path) -> None:
    """Copy the pipeline's current state (``state.json``, ``schemas/``) into ``backup/new``.

    Written before ``undo.json``: if the packages cannot be deleted, this is the state that matches
    them. Raises ``OSError``.
    """
    target = backup_dir / NEW_STATE
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir()
    for name in ("state.json", "schemas"):
        src = pipeline_dir / name
        if src.is_dir():
            shutil.copytree(src, target / name)
        elif src.is_file():
            shutil.copy2(src, target / name)


def finish_undo(
    backup_dir: Path,
    pipeline_dir: Path,
    drop: Callable[[frozenset[str]], bool],
    waiting: Callable[[frozenset[str]], bool],
) -> tuple[str | None, bool]:
    """Do the steps of a written-down undo that are not done: (problem, kept).

    problem is None when the undo is complete, else a short reason naming what failed; then
    ``undo.json`` stays so the next sync tries again. *drop* deletes the packages by id (False when
    a delete failed); *waiting* says whether any of them still waits. The old state is put back
    only while one of them still waits (so after a drop it is never put back again). When the delete
    fails with an error (not a kill), the new state is put back from ``backup/new`` instead, the
    packages stay and ``kept`` is True: they match, and the next load takes them once. Nothing is
    deleted unless the old state can be put back (the backup holds ``state.json``).
    """
    try:
        ids = read_marker(backup_dir)
    except ValueError as exc:
        return f"{exc} in {backup_dir}", False
    if ids:
        if not (backup_dir / "state.json").is_file():
            return f"{backup_dir} holds no state.json to put back, so nothing was deleted", False
        if waiting(ids):
            try:
                put_back_state(backup_dir, pipeline_dir)
            except OSError as exc:
                return f"the old pipeline state could not be put back ({exc})", False
            if not drop(ids):
                new = backup_dir / NEW_STATE
                if not new.is_dir():
                    return (
                        f"this run's waiting data under {pipeline_dir} could not be deleted",
                        False,
                    )
                try:
                    put_back_state(new, pipeline_dir)
                except OSError as exc:
                    return f"the new pipeline state could not be put back ({exc})", False
                kept = True
            else:
                kept = False
        else:
            kept = False
    else:
        kept = False
    try:
        remove_marker(backup_dir)
    except OSError as exc:
        return f"undo.json could not be removed ({exc})", False
    shutil.rmtree(backup_dir, ignore_errors=True)  # without the marker it is a plain leftover
    return None, kept
