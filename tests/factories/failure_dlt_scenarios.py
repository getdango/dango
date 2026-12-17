"""tests/factories/failure_dlt_scenarios.py

dlt scenarios for the failure-injection tests: real dlt pipelines into a real DuckDB warehouse, from
an offline source with a replace table, a merge table (primary key, incremental) and an append table
(incremental). Plain syncs, a staged full refresh and a replace-only full refresh, through both
sync methods (the registry method and dlt_native).
"""

from __future__ import annotations

import contextlib
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import patch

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


def warned(project: Path) -> dict[str, Counter]:
    """Per table, the live rows of the loads the source's saved possible-duplicates warning names.

    A kill after a load job committed and before dlt marked it done makes the next sync run that job
    again (``possible_duplicates.py``); Dango saves that warning before the load. Only its tables,
    in its dataset, and only rows carrying one of its load ids are returned.
    """
    from dango.utils.possible_duplicates import read_warning

    warning = read_warning(project, NAME) or {}
    if warning.get("dataset") != SCHEMA:
        return {}
    out: dict[str, Counter] = {}
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        for table, load_ids in (warning.get("tables") or {}).items():
            if table in TABLES and load_ids:
                rows = con.execute(
                    f'SELECT id, v FROM "{SCHEMA}"."{table}" WHERE _dlt_load_id IN '
                    "(SELECT unnest(?::VARCHAR[]))",
                    [list(load_ids)],
                ).fetchall()
                out[table] = Counter(tuple(r) for r in rows)
    finally:
        con.close()
    return out


def leave_waiting_package(project: Path, method: str, tables: tuple[str, ...]) -> None:
    """A plain sync of NOW whose load fails before it writes anything: its package waits in the
    real pipeline, with the position that matches it (the next plain sync loads it)."""
    from dlt.pipeline.pipeline import Pipeline

    failing = patch.object(Pipeline, "load", side_effect=OSError(5, "load failed (fixture)"))
    with failing, contextlib.suppress(OSError):  # the registry method raises it on
        assert sync(project, method, NOW, tables)["status"] == "failed"
    pipelines = project / "dlt_data" / "pipelines" / NAME / "normalize"
    assert any(pipelines.rglob("*")), "the failed load must leave its package waiting"


def dlt_scenario(
    name: str,
    method: str,
    tables: tuple[str, ...],
    now: dict[str, Any],
    whole: bool = False,
    recover: bool = False,
    waiting: bool = False,
    **run_kwargs: Any,
) -> Scenario:
    """With *recover*, a next sync refused because a load was aborted after part of it was written
    (B05), or because a staged full refresh stopped between its swap and its saved position (V4-1),
    is followed by the recovery that refusal names, ``--full-refresh``, as a user would. With
    *waiting*, the run starts with a failed load's package waiting in the real pipeline."""

    def prepare(project: Path) -> None:
        assert sync(project, method, BEFORE, tables)["status"] == "success"
        if waiting:
            leave_waiting_package(project, method, tables)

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
        warned=warned,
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
        # V4-1: a kill between the swap and the saved position stops plain syncs until the
        # refresh is run again (the follow then runs it, as the refusal says)
        dlt_scenario(
            "dlt-staged-full-refresh",
            "dlt",
            MIXED,
            NOW_REFRESH,
            whole=True,
            recover=True,
            full_refresh=True,
        ),
        dlt_scenario(
            "native-staged-full-refresh",
            "native",
            MIXED,
            NOW_REFRESH,
            whole=True,
            recover=True,
            full_refresh=True,
        ),
        # A failed load's package waits in the real pipeline: the refresh drops it after the swap,
        # and plain syncs stay stopped until it has (a plain sync would load its rows again)
        dlt_scenario(
            "dlt-staged-full-refresh-waiting",
            "dlt",
            MIXED,
            NOW_REFRESH,
            whole=True,
            recover=True,
            waiting=True,
            full_refresh=True,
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
