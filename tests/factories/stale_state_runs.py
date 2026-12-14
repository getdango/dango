"""tests/factories/stale_state_runs.py

Helpers for the V3-1 tests (`tests/unit/test_stale_sync_state*.py`): a project synced by 1.0.14,
upgraded and downgraded again, played with real dlt and DuckDB. 1.0.14 is a sync with
``DLT_DATA_DIR`` set to dlt's machine-wide folder, where 1.0.14 keeps its state.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from dango.ingestion.pipeline_home import machine_pipelines_dir
from tests.factories.dlt_state_projects import entry, ids, project, run_sync

NAME = "ev"
REPO = Path(__file__).resolve().parents[2]


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def legacy_sync(
    root: Path, method: str, rows: int, name: str = NAME, **kwargs: Any
) -> dict[str, Any]:
    """A sync as 1.0.14 makes it: state in dlt's machine-wide folder."""
    saved = os.environ.get("DLT_DATA_DIR")
    os.environ["DLT_DATA_DIR"] = str(machine_pipelines_dir().parent)
    try:
        return run_sync(root, method, name, rows, **kwargs)
    finally:
        if saved is None:
            os.environ.pop("DLT_DATA_DIR", None)
        else:
            os.environ["DLT_DATA_DIR"] = saved


def project_folder(root: Path) -> Path:
    return root / ".dlt" / "pipelines" / NAME


def machine_folder() -> Path:
    return machine_pipelines_dir() / NAME


def downgraded(tmp_path: Path, method: str) -> Path:
    """1.0.14 (1..5), upgrade (6..8), downgrade (1.0.14 continues from 5: 6..10, its own
    duplicates 6..8). The project folder now holds a stale position (8)."""
    root = project(tmp_path, "p", entry(NAME))
    assert legacy_sync(root, method, 5)["status"] == "success"
    assert run_sync(root, method, NAME, 8)["status"] == "success"  # upgrade: adopts, 6..8
    assert legacy_sync(root, method, 10)["status"] == "success"  # downgrade
    assert ids(root, NAME) == sorted(upto(10) + [6, 7, 8])
    return root


AFTER_DOWNGRADE = sorted(upto(10) + [6, 7, 8])


def kept_old_folders(root: Path) -> list[Path]:
    return sorted((root / ".dlt").glob(f"pipelines.replaced-*/old/{NAME}"))


def check(root: Path, safe: bool = False) -> Any:
    from dango.ingestion.stale_state import check_saved_position

    return check_saved_position(root, NAME, NAME, lambda: safe)
