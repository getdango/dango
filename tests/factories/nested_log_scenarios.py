"""tests/factories/nested_log_scenarios.py

A dlt scenario whose append table has lists inside its rows, so dlt also writes child tables:
``log__tags`` (a direct child of ``log``) and ``log__notes__words`` (a child of ``log__notes``).
Real dlt pipeline into a real DuckDB warehouse, offline source, dlt_native sync method.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import dlt
import duckdb

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import sync as sync_method
from tests.factories.failure_cases import Scenario

NAME = "ev"
SCHEMA = f"raw_{NAME}"
TABLES = ("log", "log__tags", "log__notes", "log__notes__words")
BEFORE = list(range(1, 6))
NOW = list(range(1, 9))  # ids 6-8 are new


def _source(ids: list[int]) -> Any:
    @dlt.resource(name="log", write_disposition="append")
    def log(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        for i in ids:
            yield {
                "id": i,
                "v": f"l{i}",
                "tags": [f"t{i}a", f"t{i}b"],
                "notes": [{"n": f"n{i}", "words": [f"w{i}x", f"w{i}y"]}],
            }

    @dlt.source(name=NAME)
    def src() -> Any:
        yield log

    return src()


def sync(project: Path, ids: list[int]) -> Any:
    return sync_method(DltPipelineRunner(project), "native", NAME, _source(ids))


def read(project: Path) -> dict[str, Counter]:
    """How many times each ``_dlt_id`` is stored, by table: ``{table: Counter(_dlt_id)}``."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        out: dict[str, Counter] = {}
        for table in TABLES:
            rows = con.execute(f'SELECT _dlt_id FROM "{SCHEMA}"."{table}"').fetchall()
            out[table] = Counter(r[0] for r in rows)
        return out
    finally:
        con.close()


SCENARIOS: dict[str, Scenario] = {
    "native-nested-log-sync": Scenario(
        name="native-nested-log-sync",
        prepare=lambda project: sync(project, BEFORE),
        run=lambda project: sync(project, NOW),
        read=read,
        follow=lambda project: sync(project, NOW),
    )
}
