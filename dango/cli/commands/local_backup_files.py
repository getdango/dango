"""dango/cli/commands/local_backup_files.py

Helpers for the local ``dango backup`` commands: which archive members a restore writes, where and how they land, what it does to dlt state, and how a safety backup adds a directory tree.
"""

from __future__ import annotations

import contextlib
import os
import stat
import tarfile
from pathlib import Path, PurePath

from rich.markup import escape

from dango.cli import console
from dango.platform.cloud.backup import (
    BACKUP_DIRS,
    BACKUP_FILES,
    DATABASE_FILES,
    METABASE_CONFIG_FILE,
    wal_sidecar_names,
)
from dango.platform.cloud.backup_restore import is_backup_excluded
from dango.platform.cloud.restore_pipeline_state import (
    DUPLICATE_ROWS_WARNING,
    pipeline_names,
    set_aside_pipeline_state,
)
from dango.utils.restore_marker import clear_marker, read_marker, write_marker

SRV_PREFIX = "/srv/dango/project/"

_ON_WINDOWS = os.name == "nt"

#: Windows reserves these names for devices, with or without an extension.
_WINDOWS_DEVICES = frozenset(
    ["con", "prn", "aux", "nul", "conin$", "conout$"]
    + [port + digit for port in ("com", "lpt") for digit in "0123456789¹²³"]
)
#: Not allowed in a Windows file name; ``\\`` separates and ``:`` names a drive or a stream.
_WINDOWS_FORBIDDEN = frozenset('\\:<>"|?*') | frozenset(map(chr, range(32)))


def add_tree(tf: tarfile.TarFile, root: Path, arcname: str) -> None:
    """Add regular files and directories below *root* as *arcname*/…, never following links.

    ``BACKUP_EXCLUDES`` names are left out; links and special files are left out with a
    warning (a restore refuses archives that contain them).  Open *tf* with
    ``dereference=True``, or the other names of a hard linked file become link members.
    """
    tf.add(str(root), arcname=arcname, recursive=False)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        prefix = arcname if rel_dir == "." else f"{arcname}/{rel_dir}"
        kept_dirs = []
        for name in sorted(dirnames):
            path = Path(dirpath) / name
            if is_backup_excluded(name):
                continue
            if path.is_symlink():
                console.print(
                    f"[yellow]Warning:[/yellow] Not in safety backup (link): {escape(f'{prefix}/{name}')}"
                )
                continue
            tf.add(str(path), arcname=f"{prefix}/{name}", recursive=False)
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if is_backup_excluded(name):
                continue
            if path.is_symlink() or not path.is_file():
                console.print(
                    "[yellow]Warning:[/yellow] Not in safety backup (link or special file): "
                    f"{escape(f'{prefix}/{name}')}"
                )
                continue
            tf.add(str(path), arcname=f"{prefix}/{name}", recursive=False)


def clear_sidecar(sidecar: Path, keep_suffix: str) -> None:
    """Delete a live WAL sidecar, or rename it with *keep_suffix* when one is given."""
    if not keep_suffix:
        sidecar.unlink(missing_ok=True)
    elif sidecar.exists():
        kept = sidecar.with_name(sidecar.name + keep_suffix)
        sidecar.replace(kept)
        console.print(f"[yellow]Warning:[/yellow] Live database WAL kept as {kept}")


def replace_file(tmp: Path, dest: Path) -> None:
    """Rename *tmp* over *dest*.  Windows refuses that for a read-only *dest* (git objects).

    There, a refused plain file with no other name is made writable and replaced once, and
    made read-only again if that fails too.  Nothing else is ever changed: not a link, a
    directory or a file with a second (hard linked) name, which shares its attributes.
    """
    try:
        os.replace(tmp, dest)
        return
    except PermissionError as exc:
        if not _ON_WINDOWS:
            raise
        refused = exc
    failed = (
        f"Could not replace {dest}: {refused.strerror}. Close any program that has it open "
        "and check you may change it, then run the restore again."
    )
    try:
        info = os.lstat(dest)
    except OSError:
        raise PermissionError(failed) from refused
    if not stat.S_ISREG(info.st_mode) or info.st_mode & stat.S_IWRITE:
        raise PermissionError(failed) from refused
    if info.st_nlink != 1:
        raise PermissionError(
            f"Could not replace {dest}: it is read-only and has another name elsewhere (a hard "
            "link), which Dango does not change. Delete this file, then run the restore again."
        ) from refused
    try:
        os.chmod(dest, info.st_mode | stat.S_IWRITE)
        os.replace(tmp, dest)
    except BaseException as exc:
        if os.path.lexists(tmp):  # not renamed: dest is still the old file
            with contextlib.suppress(OSError):
                os.chmod(dest, info.st_mode)
        if isinstance(exc, PermissionError):
            raise PermissionError(failed) from exc
        raise


def reset_state_for_restored_warehouse(
    project_root: Path,
    live_pipelines: list[str],
    on_server: bool,
    already_moved: list[Path] | None = None,
) -> Exception | None:
    """After the warehouse was replaced: move the dlt state aside and warn about duplicates.

    Also runs while a restore is failing or was interrupted, so it does not raise: each
    pipeline is moved on its own, every failure is printed, and the first one is returned
    for the caller to raise when nothing else failed.  *already_moved* is state moved aside
    before the warehouse was renamed; it is reported with the rest.
    """
    try:
        restored = pipeline_names(project_root)
    except Exception:  # an unexpected load error must not leave the state in place
        restored = None
    if restored is None:
        console.print(
            "[yellow]Warning:[/yellow] The restored sources.yml could not be loaded; "
            "resetting dlt state for the sources the project had before the restore."
        )
    extra_root = project_root / ".dlt" / "pipelines" if on_server else None
    moved: list[Path] = list(already_moved or [])
    failed: list[tuple[str, Exception]] = []
    for name in sorted(set(live_pipelines + (restored or []))):
        try:
            moved += set_aside_pipeline_state([name], extra_root)
        except Exception as exc:
            failed.append((name, exc))
    for kept in moved:
        console.print(
            f"[yellow]Note:[/yellow] Live dlt pipeline state moved to {escape(str(kept))}"
        )
    for name, error in failed:
        console.print(
            f"[red]Error:[/red] Could not move the dlt state of pipeline {escape(name)} aside: "
            f"{escape(str(error))}. Rows loaded since the backup could be missed, so syncs are "
            "refused: close what holds its directory under .dlt/pipelines (or rename it), then "
            "run the restore again."
        )
    console.print(f"[yellow]Warning:[/yellow] {DUPLICATE_ROWS_WARNING}")
    return failed[0][1] if failed else None


class RestoreState:
    """What one restore does about dlt state and the unfinished-restore marker.

    A restore that replaces the warehouse has to move dlt's state aside too, and no two renames
    are atomic together.  So: the marker (which makes syncs refuse) is written before the first
    file changes, the state is moved before the warehouse is renamed, and the marker is removed
    only when both agree again.  A killed restore leaves the marker behind.
    """

    def __init__(self, project_root: Path, archive_path: Path, on_server: bool) -> None:
        previous = read_marker(project_root)
        self.project_root = project_root
        self.archive_path = archive_path
        self.on_server = on_server
        self.was_unfinished = previous is not None
        names = (previous or {}).get("pipelines")
        known = [n for n in names if isinstance(n, str)] if isinstance(names, list) else []
        self.pipelines = sorted(set((pipeline_names(project_root) or []) + known))
        self._moves: list[tuple[Path, Path]] = []
        self._wals: list[Path] = []

    def begin(self) -> None:
        """Before the first file of a restore that brings back the warehouse (raises OSError)."""
        write_marker(self.project_root, self.archive_path, self.pipelines)

    def before_warehouse(self, sidecars: list[Path]) -> None:
        """Just before the warehouse's WAL *sidecars* are cleared and it is renamed into place.

        A pipeline that cannot be moved here is tried again, and reported, by :meth:`finish`.
        """
        self._wals += [p for p in sidecars if p.is_file() and p.stat().st_size > 0]
        extra_root = self.project_root / ".dlt" / "pipelines" if self.on_server else None
        for name in self.pipelines:
            with contextlib.suppress(Exception):
                set_aside_pipeline_state([name], extra_root, self._moves)

    def finish(self, warehouse_replaced: bool) -> Exception | None:
        """After the restore, however it ended: reset or put back the state, then the marker.

        Returns the first failure of the reset (the caller raises it when nothing else failed).
        """
        failure: Exception | None = None
        if warehouse_replaced:
            moved = [new for _, new in self._moves if os.path.lexists(new)]
            failure = reset_state_for_restored_warehouse(
                self.project_root, self.pipelines, self.on_server, moved
            )
            settled = failure is None
        else:
            put_back = self._put_state_back()
            # A cleared WAL may have held rows the kept state counts as loaded.
            wal_kept = all(os.path.lexists(p) for p in self._wals)
            settled = put_back and wal_kept and not self.was_unfinished
        if settled:
            try:
                clear_marker(self.project_root)
            except OSError as exc:
                console.print(
                    f"[red]Error:[/red] Syncs are refused until this file is deleted: "
                    f"{escape(str(exc))}"
                )
        elif read_marker(self.project_root) is not None:
            console.print(
                "[red]Syncs are refused[/red] for this project until a restore that brings back "
                "the warehouse completes. Run the restore again."
            )
        return failure

    def _put_state_back(self) -> bool:
        """Undo the moves (the warehouse was not replaced).  False if any state stays aside."""
        complete = True
        for old, new in reversed(self._moves):
            if not os.path.lexists(new):
                continue
            try:
                if os.path.lexists(old):
                    raise FileExistsError(f"{old} exists again")
                new.replace(old)
            except OSError as exc:
                complete = False
                console.print(
                    f"[red]Error:[/red] Could not put the dlt state back from {escape(str(new))}: "
                    f"{escape(str(exc))}"
                )
        return complete


def member_rel_path(name: str) -> str:
    """Map an archive member name to a path relative to the project root."""
    if name.startswith(SRV_PREFIX):
        return name[len(SRV_PREFIX) :]
    if name.startswith("backup-") and "/" in name:
        # Legacy path: backup-TIMESTAMP/project/...
        return name.split("/", 1)[1]
    return name


DB_SIDECARS = frozenset(side for db in DATABASE_FILES for side in wal_sidecar_names(db))


def is_backup_member(rel_path: str) -> bool:
    """True if *rel_path* is something a Dango backup contains (secrets never are)."""
    if rel_path in ("manifest.json", METABASE_CONFIG_FILE) or rel_path in BACKUP_FILES:
        return True
    if rel_path in DB_SIDECARS:  # carried by a safety backup when a checkpoint failed
        return True
    return any(rel_path.startswith(d + "/") for d in BACKUP_DIRS)


def is_safe_member_path(rel_path: str, *, windows: bool = os.name == "nt") -> bool:
    """True if every part of *rel_path* is an ordinary file name on this system.

    ``..`` is refused everywhere: it passes the prefix check of :func:`is_backup_member`
    and then points somewhere else.  On Windows, names the system would reject, rewrite
    or open as something other than that file are refused too.
    """
    parts = rel_path.split("/")
    if ".." in parts:
        return False
    return not windows or not any(
        _WINDOWS_FORBIDDEN.intersection(part)
        or part.endswith((".", " "))
        or part.split(".", 1)[0].rstrip(" ").lower() in _WINDOWS_DEVICES
        for part in parts
    )


def is_inside(dest: PurePath, root: PurePath) -> bool:
    """True if resolved path *dest* is below resolved path *root* (case as the system treats it)."""
    return root in dest.parents
