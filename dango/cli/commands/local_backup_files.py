"""dango/cli/commands/local_backup_files.py

Helpers for the local ``dango backup`` commands: which archive members a restore writes, where and how they land, what it does to dlt state, and how a safety backup adds a directory tree.
"""

from __future__ import annotations

import contextlib
import os
import stat
import tarfile
import tempfile
import unicodedata
from pathlib import Path, PurePath

import click
from rich.markup import escape

from dango.cli import console
from dango.ingestion.pipeline_home import NOTHING_COPIED_FOR_RESTORE, adopt_for_restore
from dango.platform.cloud.backup import (
    BACKUP_DIRS,
    BACKUP_FILES,
    DATABASE_FILES,
    METABASE_CONFIG_FILE,
    wal_sidecar_names,
)
from dango.platform.cloud.backup_destination import CLOUD_CONFIG_FILE
from dango.platform.cloud.backup_restore import WAREHOUSE_FILE, is_backup_excluded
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


#: ``IO_REPARSE_TAG_MOUNT_POINT``: a Windows folder junction (or a volume mounted on a folder).
_JUNCTION_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def is_link_or_junction(info: os.stat_result) -> bool:
    """True if *info* (from ``os.lstat``) is a symlink or a Windows folder junction.

    ``Path.is_symlink()`` is False for a junction, and ``os.walk`` goes into one, but it points
    elsewhere on the disk just like a symlink.  Other reparse points (cloud-sync placeholders such
    as OneDrive's) are ordinary folders and are not matched.  POSIX has no reparse tag.
    """
    if stat.S_ISLNK(info.st_mode):
        return True
    return getattr(info, "st_reparse_tag", 0) == _JUNCTION_TAG


def _is_link(path: Path) -> bool:
    """True if *path* is a symlink or a junction (a path that cannot be read counts as one)."""
    try:
        return is_link_or_junction(os.lstat(path))
    except OSError:
        return True


def add_tree(tf: tarfile.TarFile, root: Path, arcname: str) -> None:
    """Add regular files and directories below *root* as *arcname*/…, never following links.

    ``BACKUP_EXCLUDES`` names are left out; links (Windows folder junctions included) and special
    files are left out with a warning (a restore refuses archives that contain them).  Open *tf*
    with ``dereference=True``, or the other names of a hard linked file become link members.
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
            if _is_link(path):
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
    extra_root = project_root / ".dlt" / "pipelines"  # the project's own (and the server's)
    moved: list[Path] = list(already_moved or [])
    failed: list[tuple[str, Exception]] = []
    foreign: list[Path] = []
    for name in sorted(set(live_pipelines + (restored or []))):
        try:
            moved += set_aside_pipeline_state([name], extra_root, kept_foreign=foreign)
        except Exception as exc:
            failed.append((name, exc))
    for other in sorted(set(foreign)):
        console.print(
            f"[yellow]Note:[/yellow] Kept {escape(str(other))}: it was created in another project "
            "folder, so it is not this project's sync state."
        )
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
        #: Archive names that write the warehouse on this disk (set by :meth:`check_names`).
        self.warehouse: set[str] = set()

    def check_names(self, rel_paths: list[str]) -> set[str]:
        """Before the first file: refuse names that clash here, and find the warehouse's names.

        The warehouse is recognised by where a name lands, not by its spelling: on a disk that
        ignores letter case ``data/Warehouse.duckdb`` is the warehouse, so its dlt state has to
        be moved aside too.  Two archive names that are one file on this disk are refused (only
        one of them could be kept): an error is printed and the restore aborts, nothing changed.
        """
        written = [
            rel
            for rel in rel_paths
            if rel != CLOUD_CONFIG_FILE and is_backup_member(rel) and is_safe_member_path(rel)
        ]
        try:
            refuse_name_clashes(self.project_root, written)
            self.warehouse = warehouse_names(self.project_root, written, WAREHOUSE_FILE)
            if len(self.warehouse) > 1:  # e.g. the name and its short name
                raise name_clash_error([sorted(self.warehouse)])
        except NameClashError as exc:
            console.print(f"[red]Error:[/red] {escape(str(exc))}")
            raise click.Abort() from exc
        return self.warehouse

    def begin(self) -> None:
        """Before the first file of a restore that brings back the warehouse (raises OSError).

        Makes ``.dlt/pipelines`` first (this project's current 1.0.14 positions; none when the
        warehouse being replaced cannot be read), so the state set aside is a later sync's."""
        if not self.on_server and not adopt_for_restore(self.project_root):
            console.print(f"[yellow]Note:[/yellow] {NOTHING_COPIED_FOR_RESTORE}")
        write_marker(self.project_root, self.archive_path, self.pipelines)

    def before_warehouse(self, sidecars: list[Path]) -> None:
        """Just before the warehouse's WAL *sidecars* are cleared and it is renamed into place.

        A pipeline that cannot be moved here is tried again, and reported, by :meth:`finish`.
        """
        self._wals += [p for p in sidecars if p.is_file() and p.stat().st_size > 0]
        extra_root = self.project_root / ".dlt" / "pipelines"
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
    and then points somewhere else.  So are empty and ``.`` parts (``data/./warehouse.duckdb``
    is the warehouse under a name no check would recognise; Dango never writes them).  On
    Windows, names the system would reject, rewrite or open as something other than that file
    are refused too.
    """
    parts = rel_path.split("/")
    if ".." in parts or "." in parts or "" in parts:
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


# --- names that are one file on this disk -----------------------------------------------------


class NameClashError(Exception):
    """Archive members that this disk would write to one file; raised before anything changes."""


def _name_key(rel_path: str) -> str:
    """Loose form of *rel_path*: two names a disk may treat as one file have the same key.

    It only picks candidates (a superset: case and Unicode form folded); :func:`same_destination`
    asks the disk itself.
    """
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", rel_path).casefold())


def _names_collide(directory: Path, x: str, y: str) -> bool:
    """True if this disk treats file names *x* and *y* in *directory* as the same name.

    Asks the disk: a probe file named after *x* is created in the nearest existing folder and
    looked up under *y*, then removed.  Case and Unicode-form rules differ between disks (and on
    Windows between folders), so no rule is assumed.  When the probe cannot be made (read-only
    folder, name too long) the answer is True: the caller then treats both names as one file,
    which is the safe side.
    """
    folder = directory
    while not folder.is_dir():
        if folder.parent == folder:
            return True
        folder = folder.parent
    try:
        fd, made = tempfile.mkstemp(prefix=".dango-name-probe-", suffix=f"-{x}", dir=folder)
    except (OSError, ValueError):
        return True
    os.close(fd)
    try:
        stem = made[: len(made) - len(x)]
        return os.path.lexists(stem + y)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(made)


def same_destination(project_root: Path, a: str, b: str) -> bool:
    """True if project-relative paths *a* and *b* (``/``-separated) name one file on this disk.

    Equal names always do.  Names that differ only in letter case or Unicode form do where the
    disk ignores that difference (macOS and Windows by default), whether or not the file exists.
    """
    if a == b:
        return True
    parts_a, parts_b = a.split("/"), b.split("/")
    if len(parts_a) != len(parts_b) or _name_key(a) != _name_key(b):
        return False
    folder = project_root
    for x, y in zip(parts_a, parts_b, strict=True):
        if x != y and not _names_collide(folder, x, y):
            return False
        folder = folder / x
    return True


def _short_name_of(project_root: Path, rel: str, target: str) -> bool:
    """True if *rel* is a Windows 8.3 short name (``WAREHO~1.DUC``) of existing file *target*.

    Such a name has a ``~`` and is the same file (same file id), though it has no name in common.
    """
    if "~" not in rel.rsplit("/", 1)[-1]:
        return False
    try:
        a, b = os.lstat(project_root / rel), os.lstat(project_root / target)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def warehouse_names(project_root: Path, rel_paths: list[str], warehouse: str) -> set[str]:
    """The names among *rel_paths* that write the warehouse *warehouse* on this disk."""
    key = _name_key(warehouse)
    return {
        rel
        for rel in set(rel_paths)
        if rel == warehouse
        or (_name_key(rel) == key and same_destination(project_root, rel, warehouse))
        or _short_name_of(project_root, rel, warehouse)
    }


def refuse_name_clashes(project_root: Path, rel_paths: list[str]) -> None:
    """Raise :class:`NameClashError` if two different names in *rel_paths* are one file here.

    A restore would write both, one after the other, and keep only the last: a silent loss of
    the other.  Exact repeats of one name are not a clash (the archive simply holds it twice).
    """
    groups: dict[str, set[str]] = {}
    for rel in rel_paths:
        groups.setdefault(_name_key(rel), set()).add(rel)
    clashes: list[list[str]] = []
    for names in groups.values():
        ordered = sorted(names)
        clash = {
            n
            for i, x in enumerate(ordered)
            for y in ordered[i + 1 :]
            if same_destination(project_root, x, y)
            for n in (x, y)
        }
        if clash:
            clashes.append(sorted(clash))
    if clashes:
        raise name_clash_error(clashes)


def name_clash_error(clashes: list[list[str]]) -> NameClashError:
    """The refusal for archive names that are one file on this disk, with what to do instead."""
    listed = "; ".join(", ".join(group) for group in clashes)
    return NameClashError(
        "The archive holds names that this disk treats as one file (they differ only in letter "
        f"case or accents, or one is the other's short name): {listed}. Only one of them could "
        "be kept. A backup made on a Linux server can hold such names. Nothing was restored. "
        "To restore it here, unpack the archive, rename or remove one of each group, and pack "
        "and restore it again; or restore it to the server with `dango remote backup restore "
        "<archive> --from-local`."
    )
