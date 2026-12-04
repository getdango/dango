"""tests/factories/shared_dataset_runs.py

`run_sync` with real dlt + DuckDB over sources that load named tables with chosen ids, so that two
sources sharing one dataset can be told apart row by row. dbt, post-sync hooks, dependency installs
and the registry source loader are replaced.
"""

from __future__ import annotations

import importlib as _real_importlib
import types
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from dango.config.models import CSVSourceConfig, DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from tests.factories.refresh_cursor_runs import events, source

FILE_KINDS = ["local_files", "csv"]


def file_source(kind: str, name: str) -> DataSource:
    directory = Path("data") / "uploads" / name
    if kind == "csv":
        return DataSource(name=name, type=SourceType.CSV, csv=CSVSourceConfig(directory=directory))
    config = LocalFilesSourceConfig(directory=directory)
    return DataSource(name=name, type=SourceType.LOCAL_FILES, local_files=config)


def file_entry_of(kind: str, name: str) -> dict[str, Any]:
    return {"name": name, "type": kind, kind: {"directory": f"data/uploads/{name}"}}


def write_ids(root: Path, name: str, ids: list[int]) -> None:
    folder = root / "data" / "uploads" / name
    folder.mkdir(parents=True, exist_ok=True)
    text = "id\n" + "".join(f"{i}\n" for i in ids)
    (folder / "rows.csv").write_text(text, encoding="utf-8", newline="\n")


def sync_tables(
    root: Path,
    sources: list[DataSource],
    contents: Mapping[str, Mapping[str, list[int]]],
    *,
    tags: bool = False,
    replacing: Collection[str] = (),
    **kwargs: Any,
) -> dict[str, Any]:
    """`run_sync` of *sources*; dlt source `n` loads the ids `contents[n][table]` into each table.

    With `tags`, every table also gets the nested table `<table>__tags`. The sources named in
    `replacing` write their tables in replace mode, the others in append mode.
    """

    def make(fixture_name: str) -> Any:
        return source(
            *[
                events(
                    0,
                    table=table,
                    store=ids,
                    incremental=False,
                    tags=tags,
                    disposition="replace" if fixture_name in replacing else "append",
                )
                for table, ids in contents[fixture_name].items()
            ]
        )

    module = types.SimpleNamespace(make=make)
    real_import = _real_importlib.import_module

    def _import(name: str, *args: Any, **kw: Any) -> Any:
        return module if name == "fixture_module" else real_import(name, *args, **kw)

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
            side_effect=lambda package, function, kw: make(kw["fixture_name"]),
        ),
        patch.object(DltPipelineRunner, "_check_oauth_token_expiry", return_value=None),
        patch.object(DltPipelineRunner, "_inject_oauth_credentials", side_effect=lambda t, kw: kw),
        patch("dango.transformation.generator.DbtModelGenerator", generator),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        return run_sync(root, sources, skip_dbt=True, **kwargs)
