"""dango/utils/restore_marker.py

The marker of a local restore that has not finished: while it exists, no source is synced.

``dango backup restore`` writes it before it changes anything in a project whose warehouse it
replaces, and removes it once the warehouse and dlt's sync state agree again.  A restore that is
killed cannot clean up, so the marker stays and the next sync is refused.  A server restore
(``dango remote rollback``, ``dango remote backup restore``, migrate) writes the same file with
``"server": true`` before its first project file changes and removes it after its last step
(``platform/cloud/restore_pipeline_state.restore_marker_cmd``); the refusal then names the
commands run from the user's computer.  Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
from pathlib import Path
from typing import Any

#: Under ``.dango/state``, which backups leave out and git ignores.
MARKER = ".dango/state/restore_incomplete.json"


def read_marker(project_root: Path) -> dict[str, Any] | None:
    """The marker's content; ``None`` without one, ``{}`` when it cannot be read."""
    path = project_root / MARKER
    if not os.path.lexists(path):
        return None
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return content if isinstance(content, dict) else {}


def write_marker(project_root: Path, archive: Path, pipelines: list[str]) -> None:
    """Write the marker (raises ``OSError``).  The temporary file is new, never a planted link."""
    path = project_root / MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({"archive": str(archive), "pipelines": pipelines}, handle)
        os.chmod(tmp, 0o644)  # a restore run as root: the service user must read it
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def clear_marker(project_root: Path) -> None:
    """Remove the marker if there is one (raises ``OSError``)."""
    path = project_root / MARKER
    if os.path.lexists(path):
        path.unlink()


def unfinished_restore_refusal(project_root: Path) -> str | None:
    """Why no source may be synced, or ``None`` when no restore is unfinished."""
    content = read_marker(project_root)
    if content is None:
        return None
    from dango.config.helpers import is_running_on_cloud

    # A server marker; or, on a server, one that cannot be read (no way to tell whose it is).
    if content.get("server") is True or (not content and is_running_on_cloud()):
        return server_restore_text(content, str(project_root / MARKER))
    archive = content.get("archive")
    if isinstance(archive, str) and archive:
        # A Windows path cannot contain '"', so double quotes are always enough there.
        target = f'"{archive}"' if os.name == "nt" else shlex.quote(archive)
    else:
        target = "<backup file>"
    return (
        "A `dango backup restore` of this project did not finish, so the warehouse and the "
        "saved sync position may not match and a sync could skip or duplicate rows. Run "
        f"`dango stop`, then `dango backup restore {target} --yes` (or restore another backup "
        "that includes the warehouse). Syncs are refused until a restore completes. "
        "`dango backup` lists the backups in .dango/backups, including the safety backup taken "
        "before the unfinished restore. If no backup is left, delete "
        f"{MARKER} to sync anyway; rows loaded since the backup may then be missing or loaded "
        "twice."
    )


_BACKUP_PATH = re.compile(r"/[A-Za-z0-9._/-]*/backups/[A-Za-z0-9._/-]+\.tar\.gz")


def backup_path_ok(path: object) -> bool:
    """True for a path that may be printed inside a command: an absolute ``…/backups/….tar.gz``
    of plain characters, no ``..``. A server marker is written on the server, so its values are
    data, never trusted as commands."""
    return (
        isinstance(path, str) and bool(_BACKUP_PATH.fullmatch(path)) and ".." not in path.split("/")
    )


def _as_data(value: str) -> str:
    """*value* shown as data: quoted, control characters escaped."""
    return shlex.quote(value.encode("unicode_escape").decode("ascii"))


def rollback_advice(safety: str | None, latest: str | None = None) -> str:
    """The way back after a failed or stopped server restore.

    *safety* is named as a command only when :func:`backup_path_ok`; any other value is shown
    quoted, as data. *latest* (this run's own backup, when an earlier unfinished restore's is
    named) is offered for the case where that earlier restore did complete and only its marker
    was left.
    """
    if not safety:
        return ""
    if not backup_path_ok(safety):
        return (
            "The restore marker names an unexpected backup path, shown here only as data: "
            f"{_as_data(safety)}. List the backups with `dango remote backup list`."
        )
    q = shlex.quote(safety)
    text = (
        f"Your data from before the restore is kept in {q}; "
        f"`dango remote rollback --backup {q}` puts it back."
    )
    if latest and latest != safety and backup_path_ok(latest):
        ql = shlex.quote(latest)
        text += (
            f" That is the backup from before an earlier restore that did not finish; this "
            f"run's own, {ql}, holds the server as that restore left it. If that restore did "
            f"complete (only its marker was left), use {ql} instead."
        )
    return text


def server_restore_text(content: dict[str, Any], marker_path: str) -> str:
    """What a server marker's *content* means: why syncs there are refused and the way out."""
    archive = content.get("archive")
    safety = content.get("safety")
    source = f" (from {_as_data(archive)})" if isinstance(archive, str) and archive else ""
    back = ""
    if backup_path_ok(safety):
        back = (
            ", or put the server back as it was before it: "
            f"`dango remote rollback --backup {shlex.quote(str(safety))}`"
        )
    unexpected = ""
    if isinstance(safety, str) and safety and not backup_path_ok(safety):
        unexpected = (
            " The marker names an unexpected backup path, shown here only as data: "
            f"{_as_data(safety)}."
        )
    return (
        f"A restore of this server{source} did not finish, so the warehouse, the saved sync "
        "positions, the uploaded files and the dashboards may not match, and a sync could skip, "
        "duplicate or remove rows. Syncs on the server are refused until a restore completes. "
        f"From your computer, run that restore again{back}.{unexpected} To sync anyway, delete "
        f"{marker_path} on the server; rows loaded since the backup may then be missing or "
        "loaded twice."
    )
