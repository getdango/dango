"""tests/factories/ownership_runs.py

Real dlt loads, hand-run SQL and `dango db clean` for the ownership-proof tests.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import dlt
import duckdb
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import tables_by_schema, warehouse
from tests.factories.dlt_state_projects import db_clean, entry, write_sources
from tests.factories.empty_guard_runs import resource, sync

DLT_TABLES = ["_dlt_loads", "_dlt_pipeline_state", "_dlt_version"]
NESTED = [{"id": 1, "kids": [{"k": 1}]}, {"id": 2, "kids": []}]


def sql(root: Path, *statements: str) -> None:
    warehouse(root).parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(warehouse(root)))
    try:
        for statement in statements:
            con.execute(statement)
    finally:
        con.close()


def source_with(name: str, *tables: tuple[str, str]) -> Any:
    """A dlt source `name` with one resource per (table, write disposition), nested rows."""

    @dlt.source(name=name)
    def _src() -> Any:
        return [
            resource(table, NESTED, mode, **({"primary_key": "id"} if mode == "merge" else {}))
            for table, mode in tables
        ]

    return _src()


def load(
    root: Path,
    name: str,
    *tables: tuple[str, str],
    dataset: str | None = None,
    full_refresh: bool = False,
) -> None:
    native = {"dataset_name": dataset} if dataset else None
    result = sync(
        DltPipelineRunner(root),
        "native",
        name,
        source_with(name, *(tables or [("events", "append")])),
        native=native,
        full_refresh=full_refresh,
    )
    assert result["status"] == "success", result


def load_then_remove(root: Path, name: str, *tables: tuple[str, str], **kwargs: Any) -> None:
    write_sources(root, entry(name))
    load(root, name, *tables, **kwargs)
    write_sources(root)


def cleaned(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    result = db_clean(root, monkeypatch)
    assert result.exit_code == 0, result.output
    return result.output


def raw_tables(root: Path) -> dict[str, list[str]]:
    return {s: t for s, t in tables_by_schema(root).items() if s.startswith("raw")}
