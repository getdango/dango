"""tests/factories/shared_pipeline_child.py

Real dlt + DuckDB syncs of sources that share one dlt pipeline, through the real `run_sync`. Run as
``python -m tests.factories.shared_pipeline_child <root> <kind> <name> <count> [gate]`` for a sync in
its own process; `sync_here()` is the same sync in the calling process.

*kind* is ``native`` (a `dlt_native` source with ``pipeline_name: shared``) or ``dlt`` (the registry
method: a source named ``shared``, whose pipeline name is its own name). Each sync loads the append
table ``log`` with ids 1..count on an incremental ``id`` cursor. With a *gate* folder the sync writes
``<gate>/paused`` just before its last row and waits for ``<gate>/go``.
"""

from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import dlt
import yaml

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync

NATIVE = {"source_module": "fixture_module", "source_function": "make", "pipeline_name": "shared"}


def write_project(root: Path, *entries: tuple[str, str]) -> None:
    """A project whose sources.yml lists (*kind*, *name*) entries as `sync_here()` syncs them."""
    (root / ".dango").mkdir(parents=True, exist_ok=True)
    (root / "data").mkdir(exist_ok=True)
    (root / ".dango" / "project.yml").write_text(
        yaml.safe_dump({"project": {"name": "P", "created_by": "t@example.com", "purpose": "t"}}),
        encoding="utf-8",
    )
    sources = [
        {"name": name, "type": "dlt_native", "dlt_native": NATIVE}
        if kind == "native"
        else {"name": name, "type": "chess"}
        for kind, name in entries
    ]
    (root / ".dango" / "sources.yml").write_text(
        yaml.safe_dump({"version": "1.0", "sources": sources}), encoding="utf-8"
    )


def _source(dlt_name: str, count: int, gate: Path | None) -> Any:
    @dlt.resource(name="log", write_disposition="append")
    def log(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        for i in range(1, count + 1):
            if gate is not None and i == count:
                (gate / "paused").write_text("1", encoding="utf-8")
                deadline = time.time() + 120
                while not (gate / "go").exists() and time.time() < deadline:
                    time.sleep(0.05)
            yield {"id": i}

    @dlt.source(name=dlt_name)
    def src() -> Any:
        return [log]

    return src()


def sync_here(
    root: Path, kind: str, name: str, count: int, gate: Path | None = None
) -> dict[str, Any]:
    """One real `run_sync` of source *name* (ids 1..count); returns the summary."""
    source = _source(f"dlt_{name}", count, gate)
    quiet = (
        patch("dango.transformation.generator.DbtModelGenerator", MagicMock()),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    )
    if kind == "native":
        config = DataSource(
            name=name,
            type=SourceType.DLT_NATIVE,
            dlt_native=DltNativeConfig(**NATIVE, function_kwargs={}),
        )
        module = types.SimpleNamespace(make=lambda: source)
        real = dlt_runner.importlib.import_module

        def _import(mod: str, *a: Any, **k: Any) -> Any:
            return module if mod == "fixture_module" else real(mod, *a, **k)

        with (
            patch("dango.ingestion.dlt_runner.importlib.import_module", side_effect=_import),
            quiet[0],
            quiet[1],
        ):
            return run_sync(root, [config], skip_dbt=True)
    config = DataSource(name=name, type=SourceType.CHESS)
    with (
        patch(
            "dango.ingestion.dlt_runner.get_source_metadata",
            return_value={"dlt_package": "fixture", "dlt_function": "fixture_func"},
        ),
        patch.object(DltPipelineRunner, "_build_source_config", return_value={}),
        patch.object(DltPipelineRunner, "_load_dlt_source", return_value=source),
        patch.object(DltPipelineRunner, "_check_oauth_token_expiry", return_value=None),
        patch.object(DltPipelineRunner, "_inject_oauth_credentials", side_effect=lambda t, k: k),
        quiet[0],
        quiet[1],
    ):
        return run_sync(root, [config], skip_dbt=True)


if __name__ == "__main__":
    root_arg, kind_arg, name_arg, count_arg = sys.argv[1:5]
    gate_arg = Path(sys.argv[5]) if len(sys.argv) > 5 else None
    summary = sync_here(Path(root_arg), kind_arg, name_arg, int(count_arg), gate_arg)
    print("RESULT " + json.dumps(summary.get("failed_sources"), default=str), flush=True)
    sys.exit(0 if summary.get("success_sources") == [name_arg] else 3)
