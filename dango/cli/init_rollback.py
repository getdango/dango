"""dango/cli/init_rollback.py

Snapshot of a project directory taken before `dango init`, and a rollback that removes only
what the init run wrote. A path that is new since the snapshot is removed only when it is one init
writes (`made_by_init`): another program may save files into `data/`, `dbt/` or a folder init just
made while init runs, and those stay.
"""

import os
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

# Pre-existing top-level directories init writes into; their contents are snapshotted so a
# rollback can tell the user's files from the ones this run added.
WRITE_DIRS = (".dango", "data", "custom_sources", "dbt", ".dlt", "metabase-plugins")

# Top-level files init itself writes. Only these are ever removed or restored, and only when
# the snapshot shows they did not exist (or, for restore, existed with other content).
INIT_FILES = (
    ".gitignore",
    ".pre-commit-config.yaml",
    "README.md",
    "CLAUDE.md",
    "AGENTS.md",
    "COMPATIBILITY.md",
    "SCALABILITY.md",
    "docker-compose.yml",
    "Dockerfile.metabase",
    "entrypoint.sh",
)
INIT_TOP_LEVEL = frozenset((*WRITE_DIRS, *INIT_FILES))

# Written by init only when missing (exclusive create, see `ProjectInitializer._create_new`): one
# is removed only when this run created it, so a file another program saved under the name
# meanwhile stays.
CREATED_IF_MISSING = frozenset(
    {
        ".gitignore",
        "README.md",
        "CLAUDE.md",
        "AGENTS.md",
        "COMPATIBILITY.md",
        "SCALABILITY.md",
        "dbt/models/marts/README.md",
        "custom_sources/__init__.py",
        "custom_sources/README.md",
    }
)

# Folders init makes inside WRITE_DIRS. A new one is removed once it is empty again.
INIT_DIRS = frozenset(
    {
        *WRITE_DIRS,
        ".dango/state",
        ".dango/logs",
        "data/uploads",
        "data/warehouse",
        "dbt/models",
        "dbt/models/staging",
        "dbt/models/intermediate",
        "dbt/models/marts",
        "dbt/analyses",
        "dbt/tests",
        "dbt/macros",
        "dbt/seeds",
        "dbt/target",
        "dbt/logs",
    }
)

# Files inside WRITE_DIRS that init writes every time (or databases and locks it opens).
_DATABASES = (".dango/auth.db", ".dango/scheduler.db", "data/warehouse.duckdb")
INIT_WRITTEN = frozenset(
    {
        ".dango/project.yml",
        ".dango/sources.yml",
        ".dango/monitors.yml",
        ".dango/auth.yml",
        ".dango/state/config.lock",
        ".dlt/config.toml",
        ".dlt/secrets.toml",
        "dbt/dbt_project.yml",
        "dbt/profiles.yml",
        # dbt's tracking cookie: `dbt docs generate --profiles-dir dbt` writes it there when
        # anonymous usage stats are on (dbt's default)
        "dbt/.user.yml",
        "dbt/macros/get_custom_schema.sql",
        "metabase-plugins/duckdb.metabase-driver.jar",
        *_DATABASES,
        *(db + suffix for db in _DATABASES for suffix in ("-wal", "-shm", "-journal", ".wal")),
    }
)

# Output folders of what init runs (dbt, the logger, the config lock): when this run made the
# folder, everything in it is that output.
GENERATED_TREES = (".dango/logs", ".dango/state", "dbt/target", "dbt/logs")

# Pre-existing files from INIT_FILES up to this size (inclusive) are copied, with their mode,
# so a file init appended to or rewrote (for example `.gitignore`) can be put back exactly.
MAX_RESTORE_BYTES = 1 << 20


@dataclass
class InitSnapshot:
    """What existed in the project directory before init wrote anything."""

    top_level: frozenset[str]
    tree: frozenset[str]
    contents: dict[str, tuple[bytes, int]] = field(default_factory=dict)


def _walk(base: Path, rel_dir: str) -> set[str]:
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(base / rel_dir):
        here = Path(dirpath).relative_to(base)
        found.update((here / name).as_posix() for name in (*dirnames, *filenames))
    return found


def take_snapshot(project_dir: Path) -> InitSnapshot:
    """Record top-level names, write-directory contents and the small files init may rewrite."""
    top_level = {p.name for p in project_dir.iterdir()} if project_dir.is_dir() else set()
    tree: set[str] = set()
    for name in WRITE_DIRS:
        path = project_dir / name
        if name in top_level and path.is_dir() and not path.is_symlink():
            tree |= _walk(project_dir, name)
    contents: dict[str, tuple[bytes, int]] = {}
    for name in INIT_FILES:
        path = project_dir / name
        try:
            # Ask the disk, not the listing: one that ignores case opens `.GITIGNORE` here too
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                if info.st_size <= MAX_RESTORE_BYTES:
                    contents[name] = (path.read_bytes(), stat.S_IMODE(info.st_mode))
        except OSError:
            continue
    return InitSnapshot(frozenset(top_level), frozenset(tree), contents)


def made_by_init(rel: str, created: frozenset[str], new_trees: frozenset[str]) -> bool:
    """Is the new path *rel* (posix, relative to the project) one this init run wrote?

    *created*: paths of CREATED_IF_MISSING this run created. *new_trees*: GENERATED_TREES that did
    not exist before the run.
    """
    if rel in created or rel in INIT_WRITTEN:
        return True
    if rel.startswith("metabase-plugins/.driver-") and rel.endswith(".tmp"):
        return True  # a download interrupted before it was moved into place
    return any(rel.startswith(f"{tree}/") for tree in new_trees)


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def rollback_to_snapshot(
    project_dir: Path,
    snapshot: InitSnapshot,
    *,
    existing_project: bool = False,
    created: frozenset[str] = frozenset(),
) -> list[str]:
    """Remove what this init run wrote since `snapshot`; return one line per action or failure
    (a folder removed whole is one line, without the paths inside it).

    A new path is removed only when `made_by_init` says init wrote it (*created*: the paths of
    CREATED_IF_MISSING this run created); a new folder init makes is removed once it is empty. Any
    other new path stays, with a "Kept" line. A link is removed, never followed.
    In an `existing_project` (`init --force`) others may be writing during the run, so no folder
    is removed and nothing inside one is deleted: only new top-level files init writes.
    """
    lines: list[str] = []
    removed_dirs: set[str] = set()
    new_trees = frozenset(
        tree
        for tree in GENERATED_TREES
        if tree.split("/")[0] not in snapshot.top_level or tree not in snapshot.tree
    )

    def drop(path: Path, rel: str) -> None:
        """Delete one created path, noting the result."""
        try:
            _remove(path)
            lines.append(f"Removed {rel}")
        except OSError as exc:
            lines.append(f"Could not remove {rel}: {exc}")

    def keep(rel: str) -> None:
        """Note a new path left in place because init did not write it."""
        lines.append(f"Kept {rel}: this init run did not write it")

    def clean_new(path: Path, rel: str) -> None:
        """Remove what init wrote at or below the new path *path*; keep everything else."""
        if path.is_symlink() or not path.is_dir():
            if path.is_symlink() and rel in INIT_DIRS:
                drop(path, rel)  # a link where init makes a folder: removing it loses nothing
            elif made_by_init(rel, created, new_trees):
                drop(path, rel)
            else:
                keep(rel)
            return
        clean_inside(path, rel)
        if rel in INIT_DIRS or made_by_init(rel, created, new_trees):
            try:
                path.rmdir()
                lines.append(f"Removed {rel}")
                removed_dirs.add(rel)
            except OSError:
                pass  # not empty: it holds something init did not write

    def clean_inside(base: Path, rel_base: str) -> None:
        """Clean every path below *base* that is new since the snapshot."""
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            lines.append(f"Could not read {rel_base}: {exc}")
            return
        for child in children:
            rel = f"{rel_base}/{child.name}"
            if rel not in snapshot.tree:
                clean_new(child, rel)
            elif child.is_dir() and not child.is_symlink():
                clean_inside(child, rel)

    for entry in sorted(project_dir.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name in snapshot.top_level:
            continue
        if name in WRITE_DIRS and not existing_project:
            clean_new(entry, name)
        elif name in INIT_FILES:
            if name not in CREATED_IF_MISSING or name in created:
                drop(entry, name)
            else:
                keep(name)

    for name in () if existing_project else WRITE_DIRS:
        base = project_dir / name
        if name not in snapshot.top_level or not base.is_dir() or base.is_symlink():
            continue
        clean_inside(base, name)

    for name, (data, mode) in snapshot.contents.items():
        path = project_dir / name
        try:
            if path.is_file() and (
                path.read_bytes() != data or stat.S_IMODE(path.stat().st_mode) != mode
            ):
                path.write_bytes(data)
                os.chmod(path, mode)
                lines.append(f"Restored {name}")
        except OSError as exc:
            lines.append(f"Could not restore {name}: {exc}")
    return [line for line in lines if not _inside_removed(line, removed_dirs)]


def _inside_removed(line: str, removed_dirs: set[str]) -> bool:
    """A "Removed" line for a path inside a folder that was removed whole: that folder's own line
    says it (dbt's output alone is dozens of files)."""
    if not line.startswith("Removed "):
        return False
    rel = line[len("Removed ") :]
    return any(rel.startswith(f"{folder}/") for folder in removed_dirs)
