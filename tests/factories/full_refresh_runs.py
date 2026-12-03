"""tests/factories/full_refresh_runs.py

`run_sync` with the real `run_source` (history entries included) over fixture sources that dlt loads
into a local DuckDB, for either sync method, plus readers for the warehouse and the sync history.
dbt, post-sync hooks, dependency installs and the registry source loader are replaced.
"""

from __future__ import annotations

import importlib as _real_importlib
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from dango.utils.sync_history import load_sync_history
from tests.factories.refresh_cursor_runs import events, source

METHODS = ["dlt_native", "registry"]

DEFAULT_ROWS = 5


def source_of(method: str, name: str, dataset: str | None = None) -> DataSource:
    """A source of either sync method (`dataset` only applies to `dlt_native`)."""
    if method == "registry":
        return DataSource(name=name, type=SourceType.CHESS)
    config = DltNativeConfig(
        source_module="fixture_module",
        source_function="make",
        function_kwargs={"fixture_name": name},
        dataset_name=dataset,
    )
    return DataSource(name=name, type=SourceType.DLT_NATIVE, dlt_native=config)


def entry_of(
    method: str, name: str, dataset: str | None = None, *, enabled: bool = True
) -> dict[str, Any]:
    """The sources.yml entry matching `source_of`."""
    if method == "registry":
        return {"name": name, "type": "chess", "enabled": enabled}
    block: dict[str, Any] = {
        "source_module": "fixture_module",
        "source_function": "make",
        "function_kwargs": {"fixture_name": name},
    }
    if dataset:
        block["dataset_name"] = dataset
    return {"name": name, "type": "dlt_native", "dlt_native": block, "enabled": enabled}


def sync_all(
    root: Path,
    sources: list[DataSource],
    *,
    rows: dict[str, int] | None = None,
    full_refresh: bool = False,
    disposition: str = "append",
) -> dict[str, Any]:
    """`run_sync` of *sources*; source `n` yields the `events` ids 1..`rows[n]` (default 5)."""

    def make(fixture_name: str) -> Any:
        count = (rows or {}).get(fixture_name, DEFAULT_ROWS)
        return source(events(count, disposition=disposition, key=disposition == "merge"))

    module = types.SimpleNamespace(make=make)
    real_import = _real_importlib.import_module

    def _import(name: str, *args: Any, **kwargs: Any) -> Any:
        return module if name == "fixture_module" else real_import(name, *args, **kwargs)

    generator = MagicMock()
    generator.return_value.generate_all_models.return_value = {}
    with (
        patch("dango.ingestion.dlt_runner.importlib.import_module", side_effect=_import),
        patch(
            "dango.ingestion.dlt_runner.get_source_metadata",
            return_value={"dlt_package": "fixture", "dlt_function": "fixture_func"},
        ),
        patch.object(DltPipelineRunner, "_check_dependencies", return_value=(True, [])),
        patch.object(
            DltPipelineRunner,
            "_build_source_config",
            side_effect=lambda config, *a, **k: {"fixture_name": config.name},
        ),
        patch.object(
            DltPipelineRunner,
            "_load_dlt_source",
            side_effect=lambda package, function, kwargs: make(kwargs["fixture_name"]),
        ),
        patch.object(DltPipelineRunner, "_check_oauth_token_expiry", return_value=None),
        patch.object(
            DltPipelineRunner, "_inject_oauth_credentials", side_effect=lambda t, kwargs: kwargs
        ),
        patch("dango.transformation.generator.DbtModelGenerator", generator),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        return run_sync(root, sources, full_refresh=full_refresh, skip_dbt=True)


def error_of(summary: dict[str, Any], name: str) -> str:
    """The one failure text of source *name*, on one line."""
    failed = [f for f in summary["failed_sources"] if f["name"] == name]
    assert len(failed) == 1, summary["failed_sources"]
    return " ".join(str(failed[0]["error"]).split())


def last_history(root: Path, name: str) -> dict[str, Any]:
    return load_sync_history(root, name, limit=1)[0]
