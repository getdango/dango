"""dango/platform/cloud/restore_pipeline_state.py

What a restore does about dlt's local pipeline state: reset it (local restore) and warn (all restores).
"""

from __future__ import annotations

import time
from pathlib import Path

#: Shown by every restore that brings back a warehouse (ASCII, one line). The state is moved aside
#: and Dango does not rebuild it from the warehouse, so incremental loads start over.
DUPLICATE_ROWS_WARNING = (
    "The next sync (scheduled syncs included) of an append-type source (or merge without a key) "
    "may load rows that are already in the restored warehouse again (duplicates). Dango does not "
    "prevent or repair this yet. To check after that sync, look for repeated keys, for example: "
    "SELECT <key>, COUNT(*) FROM <schema>.<table> GROUP BY <key> HAVING COUNT(*) > 1 (the schema "
    "is raw_<source> unless the source sets dataset_name; nested <table>__<child> tables are "
    "duplicated along with their parent). Do not use --full-refresh as a fix without checking "
    "the source first: history it can no longer return is lost."
)


def pipeline_names(project_root: Path) -> list[str] | None:
    """Pipeline names of the project's sources (``None`` if sources.yml cannot be loaded)."""
    import yaml

    from dango.config.loader import ConfigLoader
    from dango.exceptions import DangoError

    try:
        sources = ConfigLoader(project_root).load_sources_config().sources
    except (DangoError, yaml.YAMLError, OSError):
        return None
    # Same rule as _resolve_pipeline_and_dataset_name in dango/cli/commands/source.py
    # (platform code cannot import cli); keep the two in step.
    return [
        (src.dlt_native.pipeline_name if src.dlt_native else None) or src.name for src in sources
    ]


def set_aside_pipeline_state(
    names: list[str],
    extra_root: Path | None = None,
    journal: list[tuple[Path, Path]] | None = None,
) -> list[Path]:
    """Move the local dlt state of pipelines *names* aside, next to themselves.

    dlt keeps it in ``<DLT_DATA_DIR or ~>/.dlt/pipelines/<name>``, a directory shared by
    every project on the machine, so only these pipelines are touched (links are renamed,
    never followed).  A restored warehouse older than that state would otherwise never
    reload the rows loaded in between.  Dango does not rebuild the state from the
    warehouse, so the next sync starts from the beginning and append-type sources can load
    duplicate rows (:data:`DUPLICATE_ROWS_WARNING`).  The target is
    ``<name>.pre-restore-<stamp>`` (numbered if taken).
    *extra_root* is a second pipelines directory handled the same way (the server's web
    service keeps its state in the project's ``.dlt/pipelines``, whatever the caller's
    environment).  Each ``(old, new)`` pair is added to *journal* before its rename, so a caller
    interrupted here can still tell what moved.  Returns the new locations.
    """
    from dango.ingestion.dlt_runner import _dlt_pipelines_dir

    roots = [_dlt_pipelines_dir()]
    if extra_root is not None and extra_root not in roots:
        roots.append(extra_root)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    moved: list[Path] = []
    for root in roots:
        for name in sorted(set(names)):
            if Path(name).name != name or name in ("", ".", ".."):
                continue
            live = root / name
            if not (live.exists() or live.is_symlink()):
                continue
            kept = root / f"{name}.pre-restore-{stamp}"
            n = 0
            while kept.exists() or kept.is_symlink():
                n += 1
                kept = root / f"{name}.pre-restore-{stamp}-{n}"
            if journal is not None:
                journal.append((live, kept))
            live.replace(kept)
            moved.append(kept)
    return moved
