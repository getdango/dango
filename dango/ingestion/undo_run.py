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
# dlt's load ids are timestamps. Only such names are ever passed on to a delete: a marker that was
# changed by hand must not make a delete reach outside the pipeline's own packages.
_LOAD_ID = re.compile(r"\d{1,20}(\.\d{1,12})?")


def write_marker(backup_dir: Path, load_ids: frozenset[str]) -> None:
    """Write ``undo.json`` atomically (a kill leaves the whole file or none). Raises ``OSError``."""
    target = backup_dir / MARKER
    temp = backup_dir / (MARKER + _TMP)
    with open(temp, "w", encoding="utf-8") as handle:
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
        if entry.name.startswith(MARKER):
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


def finish_undo(
    backup_dir: Path,
    pipeline_dir: Path,
    drop: Callable[[frozenset[str]], bool],
    waiting: Callable[[frozenset[str]], bool],
) -> str | None:
    """Do the steps of a written-down undo that are not done; None when it is complete.

    Otherwise a short reason, and ``undo.json`` stays so the next sync tries again. *drop* deletes
    the packages by id (False when a delete failed); *waiting* says whether any of them still waits.
    The state is put back only while one of them still waits (so after a drop it is never put back
    again) or when the run made none.
    """
    try:
        ids = read_marker(backup_dir)
    except ValueError as exc:
        return str(exc)
    if not ids or waiting(ids):
        try:
            put_back_state(backup_dir, pipeline_dir)
        except OSError as exc:
            return f"the old pipeline state could not be put back ({type(exc).__name__}: {exc})"
        if ids and not drop(ids):
            return "this run's waiting data could not be deleted"
    try:
        remove_marker(backup_dir)
    except OSError as exc:
        return f"{MARKER} could not be removed ({type(exc).__name__}: {exc})"
    shutil.rmtree(backup_dir, ignore_errors=True)  # without the marker it is a plain leftover
    return None
