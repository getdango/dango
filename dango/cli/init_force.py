"""dango/cli/init_force.py

`dango init --force` on an existing project: what it keeps, and the copies it saves first.
"""

import os
import secrets
import shutil
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.markup import escape

from dango.config import ConfigLoader, DangoConfig

from .init_guard import files_init_would_replace
from .utils import print_error

console = Console()

# Never written when present, so no copy is needed
_NOT_REWRITTEN = (".dango/sources.yml", ".dango/monitors.yml")
# Kept, but turning login on can still rewrite them
_ALSO_COPIED = (".dango/project.yml", ".dango/auth.yml")


def refuse_existing_project(project_dir: Path) -> None:
    """Exit because the folder is already a project, saying what `--force` would do."""
    print_error(
        f"Dango project already exists at {escape(str(project_dir))}\n"
        "Nothing was changed. 'dango init --force' reinitializes it. It keeps "
        ".dango/project.yml, sources.yml and monitors.yml. It replaces the dbt project files, "
        "Docker files and pre-commit config with new ones, after saving copies in "
        ".dango/backups/."
    )
    raise SystemExit(1)


def load_kept_config(loader: ConfigLoader) -> DangoConfig:
    """Load the existing project's configuration, or exit before anything is written."""
    try:
        return loader.load_config()
    except Exception as exc:
        print_error(f"Cannot read this project's configuration: {escape(str(exc))}")
        console.print(
            "Nothing was changed. Fix the file under .dango/ (or restore it from version "
            "control or a backup), then run 'dango init --force' again."
        )
        raise SystemExit(1) from None


def save_copies(project_dir: Path) -> str | None:
    """Copy aside every file this run may rewrite, before it writes anything.

    Returns the folder holding the copies, relative to the project, or None if there was
    nothing to copy. Exits if a copy cannot be saved. The downloaded driver jar is not copied.
    """
    replaced = [
        rel
        for rel in files_init_would_replace(project_dir)
        if rel not in _NOT_REWRITTEN and not rel.startswith("metabase-plugins/")
    ]
    files = sorted(rel for rel in (*_ALSO_COPIED, *replaced) if (project_dir / rel).is_file())
    if not files:
        return None

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        backups = project_dir / ".dango" / "backups"
        backups.mkdir(parents=True, exist_ok=True)
        dest = backups / f"init-force-{stamp}"
        if dest.exists():
            dest = backups / f"init-force-{stamp}-{secrets.token_hex(3)}"
        dest.mkdir()
        for rel in files:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project_dir / rel, dest / rel)
    except OSError as exc:
        print_error(f"Could not save copies of the current files: {escape(str(exc))}")
        console.print("No project file was changed.")
        raise SystemExit(1) from None

    folder = dest.relative_to(project_dir).as_posix()
    console.print(
        "Keeping .dango/project.yml, sources.yml and monitors.yml. Edit project.yml to change "
        "project settings."
    )
    console.print(
        f"Copies of the files this may rewrite are in {folder}:", markup=False, soft_wrap=True
    )
    for rel in files:
        console.print(f"  - {rel}", markup=False, highlight=False, soft_wrap=True)
    return folder


def finish_force_rollback(project_dir: Path, copies: str) -> None:
    """After a failed run, put the saved files back and say where they are and how to retry.

    A live file that differs from its copy (this run's output, or someone else's edit) is first
    saved under `<copies>/live-at-failure/`; if that fails it is not overwritten.
    """
    source = project_dir / copies
    set_aside = False
    for saved in sorted(path for path in source.rglob("*") if path.is_file()):
        rel = saved.relative_to(source).as_posix()
        target = project_dir / rel
        try:
            if target.is_file():
                if target.read_bytes() == saved.read_bytes():
                    continue
                live = source / "live-at-failure" / rel
                live.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, live)
                set_aside = True
            shutil.copy2(saved, target)
            line = f"  Restored {rel}"
        except OSError as exc:
            line = f"  Could not restore {rel}: {exc}"
        console.print(line, markup=False, highlight=False, soft_wrap=True)
    console.print(f"Copies of the previous files: {copies}", markup=False, soft_wrap=True)
    if set_aside:
        console.print(
            f"Files as they were when it failed: {copies}/live-at-failure",
            markup=False,
            soft_wrap=True,
        )
    console.print("Retry with: dango init --force", markup=False)


def save_project_config(loader: ConfigLoader, config: DangoConfig, *, existing: bool) -> None:
    """Write project.yml and sources.yml; in an existing project only a missing sources.yml."""
    if not existing:
        loader.save_config(config)
    elif not os.path.lexists(loader.sources_file):
        loader.save_sources_config(config.sources)
