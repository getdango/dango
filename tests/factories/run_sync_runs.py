"""tests/factories/run_sync_runs.py

`run_sync` over sources that are really synced by dlt (local fixtures, a local DuckDB), for either
sync method: `dlt_native` sources use `_run_dlt_native_source`, registry-style ones (type `chess`)
`_run_dlt_source`. The dbt and post-sync steps are replaced by no-ops.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from tests.factories.dlt_state_projects import FIXTURE_MODULE, named_source
from tests.factories.empty_guard_runs import sync


def native_source(name: str, dataset: str | None = None, *, enabled: bool = True) -> DataSource:
    config = DltNativeConfig(**FIXTURE_MODULE, dataset_name=dataset)
    return DataSource(name=name, type=SourceType.DLT_NATIVE, dlt_native=config, enabled=enabled)


def registry_source(name: str, *, enabled: bool = True) -> DataSource:
    return DataSource(name=name, type=SourceType.CHESS, enabled=enabled)


def native_entry(name: str, dataset: str | None = None, *, enabled: bool = True) -> dict[str, Any]:
    block = {**FIXTURE_MODULE, **({"dataset_name": dataset} if dataset else {})}
    return {"name": name, "type": "dlt_native", "dlt_native": block, "enabled": enabled}


def registry_entry(name: str, *, enabled: bool = True) -> dict[str, Any]:
    return {"name": name, "type": "chess", "enabled": enabled}


def file_entry(name: str, *, enabled: bool = True) -> dict[str, Any]:
    block = {"directory": f"data/uploads/{name}"}
    return {"name": name, "type": "local_files", "local_files": block, "enabled": enabled}


def run(
    root: Path, sources: list[DataSource], *, rows: int = 5
) -> tuple[dict[str, Any], list[str]]:
    """`run_sync` of *sources*; returns the summary and the names `run_source` was called for."""
    called: list[str] = []

    def run_source(self: DltPipelineRunner, config: DataSource, *args: Any, **kwargs: Any) -> Any:
        called.append(config.name)
        method = "native" if config.type == SourceType.DLT_NATIVE else "dlt"
        dataset = config.dlt_native.dataset_name if config.dlt_native else None
        native = {"dataset_name": dataset} if dataset else None
        return sync(self, method, config.name, named_source(config.name, rows), native=native)

    generator = MagicMock()
    generator.return_value.generate_all_models.return_value = {}
    with (
        patch.object(DltPipelineRunner, "run_source", autospec=True, side_effect=run_source),
        patch("dango.transformation.generator.DbtModelGenerator", generator),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        return run_sync(root, sources, skip_dbt=True), called
