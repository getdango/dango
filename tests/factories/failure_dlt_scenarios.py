"""tests/factories/failure_dlt_scenarios.py

dlt scenarios for the failure-injection tests: real dlt pipelines into a real DuckDB warehouse, from
an offline source with a replace table, a merge table (primary key, incremental) and an append table
(incremental). Plain syncs, a staged full refresh and a replace-only full refresh, through both
sync methods (the registry method and dlt_native).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import dlt
import duckdb

from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import sync as sync_method
from tests.factories.failure_cases import Scenario, Snapshot

NAME = "ev"
SCHEMA = f"raw_{NAME}"
TABLES = ("dims", "cats", "events", "log")

# What the source returns at each stage: (dims ids, events (id, updated_at), log ids, cats ids)
BEFORE = {
    "dims": [1, 2, 3],
    "cats": [1, 2],
    "events": [(i, i) for i in range(1, 6)],
    "log": list(range(1, 6)),
}
NOW = {
    "dims": [1, 2, 4],
    "cats": [3],
    "events": [(i, 9 if i == 5 else i) for i in range(1, 9)],  # id 5 changed, 6-8 new
    "log": list(range(1, 9)),
}
NOW_REFRESH = {**NOW, "events": [e for e in NOW["events"] if e[0] != 2]}  # id 2 deleted upstream


def _source(data: dict[str, Any], tables: tuple[str, ...]) -> Any:
    @dlt.resource(name="dims", write_disposition="replace")
    def dims() -> Any:
        yield from ({"id": i, "v": f"d{i}"} for i in data["dims"])

    @dlt.resource(name="cats", write_disposition="replace")
    def cats() -> Any:
        yield from ({"id": i, "v": f"c{i}"} for i in data["cats"])

    @dlt.resource(name="events", write_disposition="merge", primary_key="id")
    def events(updated_at: Any = dlt.sources.incremental("updated_at", initial_value=0)) -> Any:
        yield from ({"id": i, "updated_at": u, "v": f"e{i}.{u}"} for i, u in data["events"])

    @dlt.resource(name="log", write_disposition="append")
    def log(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i, "v": f"l{i}"} for i in data["log"])

    chosen = [r for r in (dims, cats, events, log) if r.name in tables]

    @dlt.source(name=NAME)
    def src() -> Any:
        yield from chosen

    return src()


def sync(project: Path, method: str, data: dict[str, Any], tables: tuple[str, ...], **kw: Any):
    return sync_method(DltPipelineRunner(project), method, NAME, _source(data, tables), **kw)


def read(project: Path) -> Snapshot:
    """Live rows by table: ``{table: Counter((id, v))}``."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        present = {
            name
            for (name,) in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = ?",
                [SCHEMA],
            ).fetchall()
        }
        out: Snapshot = {}
        for table in TABLES:
            if table in present:
                rows = con.execute(f'SELECT id, v FROM "{SCHEMA}"."{table}"').fetchall()
                out[table] = Counter(tuple(r) for r in rows)
        return out
    finally:
        con.close()


def dlt_scenario(
    name: str,
    method: str,
    tables: tuple[str, ...],
    now: dict[str, Any],
    whole: bool = False,
    recover: bool = False,
    **run_kwargs: Any,
) -> Scenario:
    """With *recover*, a next sync refused because a load was aborted after part of it was written
    (B05) is followed by the recovery that refusal names, ``--full-refresh``, as a user would."""

    def prepare(project: Path) -> None:
        assert sync(project, method, BEFORE, tables)["status"] == "success"

    def run(project: Path) -> Any:
        return sync(project, method, now, tables, **run_kwargs)

    def follow(project: Path) -> Any:
        result = sync(project, method, now, tables)
        if recover and result.get("error_type") == ABORTED_LOAD_ERROR_TYPE:
            result = sync(project, method, now, tables, full_refresh=True)
            assert result["status"] == "success", result
        return result

    return Scenario(
        name=name,
        prepare=prepare,
        run=run,
        read=read,
        follow=follow,
        whole=whole,
    )


MIXED = ("dims", "events", "log")
REPLACE_ONLY = ("dims", "cats")
INCREMENTAL = ("events", "log")

SCENARIOS: dict[str, Scenario] = {
    scn.name: scn
    for scn in (
        dlt_scenario("dlt-plain-sync", "dlt", MIXED, NOW),
        dlt_scenario("native-plain-sync", "native", MIXED, NOW),
        dlt_scenario("dlt-incremental-plain-sync", "dlt", INCREMENTAL, NOW),
        dlt_scenario("native-incremental-plain-sync", "native", INCREMENTAL, NOW),
        dlt_scenario("dlt-replace-plain-sync", "dlt", REPLACE_ONLY, NOW),
        dlt_scenario("native-replace-plain-sync", "native", REPLACE_ONLY, NOW),
        dlt_scenario(
            "dlt-staged-full-refresh", "dlt", MIXED, NOW_REFRESH, whole=True, full_refresh=True
        ),
        dlt_scenario("native-replace-full-refresh", "native", REPLACE_ONLY, NOW, full_refresh=True),
        # a load job failing for good (TERMINAL), or a dlt_native sync failing after its load
        # committed (EXCEPTION): the next plain sync may be refused (B05, N7)
        dlt_scenario("dlt-plain-sync-recovering", "dlt", MIXED, NOW, recover=True),
        dlt_scenario("native-plain-sync-recovering", "native", MIXED, NOW, recover=True),
        dlt_scenario("dlt-incremental-recovering", "dlt", INCREMENTAL, NOW, recover=True),
        dlt_scenario("native-incremental-recovering", "native", INCREMENTAL, NOW, recover=True),
    )
}
