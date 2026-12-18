"""dango/ingestion/shared_dlt_folder.py

dlt's machine-wide folder (``~/.dlt``) and the projects that must not share it (S3-7).

A project made in the home folder has dlt's machine-wide ``~/.dlt/pipelines`` as its own
``.dlt/pipelines``: other dlt pipelines and Dango 1.0.14 projects keep their saved state there, so
Dango cannot tell its own pipeline folders from theirs. `unsafe_project_folder()` is why ``dango
init`` refuses such a folder; `shared_machine_folder()` finds a project already made there, and
`machine_folder_refusal()` is what its deleting commands say instead (nothing is deleted, moved or
rewritten). Paths are compared with ``os.path.samefile`` (links, letter case, drive letters).

Local code: Windows, macOS, Linux, and cloud servers.
"""

from __future__ import annotations

import os
from pathlib import Path

from dango.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "MOVE_PROJECT_TEXT",
    "SHARED_DLT_FOLDER_ERROR_TYPE",
    "machine_folder_refusal",
    "shared_folder_sync_refusal",
    "shared_machine_folder",
    "unsafe_project_folder",
]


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


def _same_place(a: Path, b: Path) -> bool:
    """True when *a* and *b* are one folder (links, letter case, trailing separators ignored).

    ``os.path.samefile`` when both exist; otherwise, for the same last name, the two parents
    (``<home>/.dlt`` before ``.dlt`` exists, in another letter case), then the resolved paths
    compared as text (``os.path.normcase``), so a folder that does not exist yet is recognised.
    """
    a, b = Path(a), Path(b)
    try:
        return os.path.samefile(a, b)
    except OSError:
        pass
    if a.name and a.name == b.name and a.parent != a and b.parent != b:
        if _same_place(a.parent, b.parent):
            return True
    try:
        return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))
    except (OSError, RuntimeError):
        return False


def _within(path: Path, root: Path) -> bool:
    """True when *path* is the folder *root* or below it (`_inside()`, or as text when missing)."""
    if _inside(path, root):
        return True
    try:
        inner = os.path.normcase(str(Path(path).resolve()))
        outer = os.path.normcase(str(Path(root).resolve()))
        return os.path.commonpath([inner, outer]) == outer
    except (OSError, RuntimeError, ValueError):  # ValueError: two drives (Windows)
        return False


def _home_folders() -> list[Path]:
    """The user's home folder as dlt and Python see it (``~``), and ``%USERPROFILE%`` when set."""
    homes: list[Path] = []
    for value in (os.path.expanduser("~"), os.environ.get("USERPROFILE")):
        if value and value != "~":
            homes.append(Path(value))
    return homes


def _root_home() -> Path | None:
    """uid 0's own home folder when this process runs as root (POSIX), else None."""
    geteuid = getattr(os, "geteuid", None)  # not on Windows
    if geteuid is None or geteuid() != 0:
        return None
    try:
        import pwd

        return Path(pwd.getpwuid(0).pw_dir)
    except (ImportError, KeyError, OSError):
        return None


def _shared_home_folders() -> list[Path]:
    """The home folders whose ``.dlt`` other dlt pipelines may use.

    Not root's own home when run as root: dlt's rule for euid 0 (`global_dir()`) keeps its state
    in ``/var/dlt``, never in ``~/.dlt``, and only root can write root's home, so no other dlt
    pipeline uses that folder. A user's HOME kept under ``sudo`` stays: that user's own dlt
    tools use its ``.dlt``.
    """
    root_home = _root_home()
    return [
        home for home in _home_folders() if root_home is None or not _same_place(home, root_home)
    ]


def _machine_data_dirs() -> list[Path]:
    """dlt's machine-wide data folders, whatever ``DLT_DATA_DIR`` says.

    ``<home>/.dlt`` for each home folder (`_shared_home_folders()`: not root's own when run as
    root), and the folder dlt itself picks without ``DLT_DATA_DIR`` (``XDG_DATA_HOME``,
    ``/var/dlt`` for root, a temp folder without a home).
    """
    dirs = [home / ".dlt" for home in _shared_home_folders()]
    try:
        import warnings

        from dlt.common.runtime.run_context import global_dir

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            dirs.append(Path(global_dir()))
    except Exception as exc:  # dlt's own choice is a bonus; the home folders are the main case
        logger.debug("dlt_global_dir_unknown", error_type=type(exc).__name__)
    return dirs


def shared_machine_folder(project_root: Path) -> Path | None:
    """dlt's machine-wide data folder when this project's ``.dlt`` (or its pipelines) is it.

    That is a project made in the home folder: its ``<project>/.dlt/pipelines`` is dlt's
    ``~/.dlt/pipelines``, which every other dlt tool and every 1.0.14 project on this computer
    uses too. None for any other project (the server's ``DLT_DATA_DIR=<project>/.dlt`` included).
    """
    own = Path(project_root) / ".dlt"
    for data_dir in _machine_data_dirs():
        if _same_place(own, data_dir) or _same_place(own / "pipelines", data_dir / "pipelines"):
            return data_dir
    return None


#: ``error_type`` of a sync refused because the project's ``.dlt`` is dlt's machine-wide folder.
SHARED_DLT_FOLDER_ERROR_TYPE = "project_in_shared_dlt_folder"

#: The way out named by every refusal for a project whose ``.dlt`` is dlt's machine-wide folder.
#: Never "move .dango": in the home folder it is also Dango's machine-wide folder (the cloud token,
#: the SSH key, every project's Metabase secrets, routing and telemetry settings).
MOVE_PROJECT_TEXT = (
    "Move the project into a folder of its own (for example a new folder in your home folder): "
    "copy only the project's own files there: .dango/project.yml, .dango/sources.yml, "
    ".dango/monitors.yml, .dango/auth.yml, .dango/auth.db, .dango/dango.db, .dango/scheduler.db, "
    ".dango/history/ and .dango/state/; data/, dbt/, custom_sources/ and metabase-plugins/; "
    ".dlt/config.toml and .dlt/secrets.toml; .env; and the files 'dango init' wrote "
    "(docker-compose.yml, Dockerfile.metabase, entrypoint.sh, .gitignore, README.md, CLAUDE.md, "
    "AGENTS.md). Copy nothing else and leave the rest of the home folder's .dango and .dlt where "
    "they are: they also hold Dango's machine-wide files (cloud token, SSH key, other projects' "
    "Metabase secrets) and other pipelines' saved state. Then run 'dango sync' in the new "
    "folder; a source whose saved position stayed behind is refused there with the way on "
    "('dango sync <source> --full-refresh')."
)


def _shared_text(project_root: Path, data_dir: Path) -> str:
    return (
        f"This project is in {project_root}, so its .dlt/pipelines is dlt's machine-wide folder "
        f"({data_dir / 'pipelines'}), shared with every other dlt pipeline and Dango 1.0.14 "
        "project on this computer."
    )


def machine_folder_refusal(project_root: Path) -> str | None:
    """Why nothing in this project's pipelines folder may be deleted, moved or rewritten (or None).

    Said by `dango source remove`, `dango db clean`, a full refresh and a local restore of a
    project whose ``.dlt`` is dlt's machine-wide folder (`shared_machine_folder()`).
    """
    data_dir = shared_machine_folder(project_root)
    if data_dir is None:
        return None
    return (
        f"{_shared_text(project_root, data_dir)} Dango cannot tell its own pipeline folders there "
        f"from theirs, so it deletes, moves and rewrites none of them. {MOVE_PROJECT_TEXT}"
    )


def shared_folder_sync_refusal(project_root: Path) -> str | None:
    """Why no source of this project may sync (or None): its ``.dlt`` is dlt's machine-wide folder.

    A sync would continue from, and rewrite, another pipeline's saved position of the same name
    (rows silently skipped), or its own position kept after a source was removed (a re-added
    source loads 0 rows), and a full refresh cannot repair either there. Every source type.
    """
    data_dir = shared_machine_folder(project_root)
    if data_dir is None:
        return None
    return (
        f"{_shared_text(project_root, data_dir)} Dango does not sync a project here: a sync could "
        "continue from another pipeline's saved position of the same name and skip rows. Nothing "
        f"was loaded, changed or deleted. {MOVE_PROJECT_TEXT}"
    )


def unsafe_project_folder(folder: Path) -> str | None:
    """Why ``dango init`` must not make a project in *folder* (None when it may).

    Refused: the top of a file system or drive, the home folder (``~``, ``%USERPROFILE%``; not
    root's own when run as root, `_shared_home_folders()`), and a
    folder that holds, is, or lies inside dlt's machine-wide folder (``~/.dlt``, dlt's own
    choice) or ``DLT_DATA_DIR``: the project's ``.dlt/pipelines`` would then be a folder other dlt
    pipelines use. ``DLT_DATA_DIR=<folder>/.dlt`` (the server's layout) is the project's own.
    Links, letter case, trailing separators and relative paths do not matter.
    """
    try:
        target = Path(folder).resolve()
    except (OSError, RuntimeError):
        target = Path(os.path.abspath(folder))
    if target.parent == target:
        return f"{target} is the top of the file system"
    for home in _shared_home_folders():
        if _same_place(target, home):
            return f"{target} is your home folder"
    shared = list(_machine_data_dirs())
    operator = os.environ.get("DLT_DATA_DIR")
    if operator and not _same_place(Path(operator), target / ".dlt"):
        shared.append(Path(operator))
    for data_dir in shared:
        label = "DLT_DATA_DIR" if operator and data_dir == Path(operator) else "dlt's folder"
        if _within(data_dir, target):
            return f"{target} holds {label} {data_dir}"
        if _within(target, data_dir):
            return f"{target} is inside {label} {data_dir}"
    return None
