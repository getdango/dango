"""tests/factories/nested_log_scenarios.py

dlt scenarios whose ``log`` table has lists inside its rows, so dlt also writes child tables:
``log__tags`` (a direct child of ``log``) and ``log__notes__words`` (a child of ``log__notes``).
``log`` is an append table, or a merge table with one of dlt's merge strategies (key ``id``).
``scd2_versions()`` syncs one record whose value changes, for scd2 history. The ``-resend``
scenarios have no cursor, so every sync sends its ids again (``resend()``, values marked by a
version letter), as a merge source without an incremental cursor does. Real dlt pipelines into a
real DuckDB warehouse, offline source, dlt_native sync method.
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


# Scenario name -> how ``log`` is written
DISPOSITIONS: dict[str, Any] = {
    "native-nested-log-sync": "append",
    "native-nested-delete-insert-sync": {"disposition": "merge", "strategy": "delete-insert"},
    "native-nested-upsert-sync": {"disposition": "merge", "strategy": "upsert"},
    "native-nested-insert-only-sync": {"disposition": "merge", "strategy": "insert-only"},
    "native-nested-scd2-sync": {"disposition": "merge", "strategy": "scd2"},
}
MERGE_SCENARIOS = [name for name, d in DISPOSITIONS.items() if d != "append"]


def _key(disposition: Any) -> dict[str, str]:
    """scd2 needs no key; the other merge strategies use ``id``."""
    merge = disposition != "append" and disposition.get("strategy") != "scd2"
    return {"primary_key": "id"} if merge else {}


def _source(ids: list[int], disposition: Any = "append") -> Any:
    @dlt.resource(name="log", write_disposition=disposition, **_key(disposition))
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


def sync(project: Path, ids: list[int], disposition: Any = "append") -> Any:
    return sync_method(DltPipelineRunner(project), "native", NAME, _source(ids, disposition))


def resend(project: Path, ids: list[int], version: str, disposition: Any) -> Any:
    """Sync *ids* with no cursor (each sync sends them all again); *version* marks the values."""

    @dlt.resource(name="log", write_disposition=disposition, **_key(disposition))
    def log() -> Any:
        for i in ids:
            yield {
                "id": i,
                "v": f"l{i}{version}",
                "tags": [f"t{i}a{version}", f"t{i}b{version}"],
                "notes": [{"n": f"n{i}", "words": [f"w{i}x", f"w{i}y"]}],
            }

    @dlt.source(name=NAME)
    def src() -> Any:
        yield log

    return sync_method(DltPipelineRunner(project), "native", NAME, src())


def scd2_versions(project: Path, value: str) -> Any:
    """Sync one scd2 record (id 1) whose value is *value*, with a list inside it."""

    @dlt.resource(name="log", write_disposition={"disposition": "merge", "strategy": "scd2"})
    def log() -> Any:
        yield {"id": 1, "v": value, "tags": [f"{value}a", f"{value}b"]}

    @dlt.source(name=NAME)
    def src() -> Any:
        yield log

    return sync_method(DltPipelineRunner(project), "native", NAME, src())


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


def _scenario(name: str, disposition: Any) -> Scenario:
    return Scenario(
        name=name,
        prepare=lambda project: sync(project, BEFORE, disposition),
        run=lambda project: sync(project, NOW, disposition),
        read=read,
        follow=lambda project: sync(project, NOW, disposition),
    )


def _resend_scenario(name: str, disposition: Any) -> Scenario:
    return Scenario(
        name=name,
        prepare=lambda project: resend(project, BEFORE, "a", disposition),
        run=lambda project: resend(project, NOW, "a", disposition),
        read=read,
        follow=lambda project: resend(project, NOW, "b", disposition),
    )


SCENARIOS: dict[str, Scenario] = {name: _scenario(name, d) for name, d in DISPOSITIONS.items()}
# Scenario name -> merge disposition, for the scenarios whose next syncs send the same ids again
RESEND = {name.replace("-sync", "-resend"): DISPOSITIONS[name] for name in MERGE_SCENARIOS}
SCENARIOS |= {name: _resend_scenario(name, d) for name, d in RESEND.items()}
