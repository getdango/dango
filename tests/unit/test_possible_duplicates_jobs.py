"""tests/unit/test_possible_duplicates_jobs.py

Which started load jobs count as possibly loading rows twice: append and merge tables, and children.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from dlt.common.schema import Schema
from dlt.common.schema.utils import new_table

pytestmark = pytest.mark.unit


def schema() -> Schema:
    s = Schema("x")
    s.update_table(new_table("log", write_disposition="append"))
    s.update_table(new_table("log__items", parent_table_name="log"))
    s.update_table(new_table("log__items__tags", parent_table_name="log__items"))
    s.update_table(new_table("events", write_disposition="merge"))
    s.update_table(new_table("events__lines", parent_table_name="events"))
    s.update_table(new_table("dims", write_disposition="replace"))
    # dlt's own state table is a root append table too: its rows are dlt's, never warned of
    s.update_table(new_table("_dlt_pipeline_state", write_disposition="append"))
    return s


def job(table: str, file_format: str = "insert_values") -> str:
    return f"/load/normalized/1/started_jobs/{table}.abc123.0.{file_format}"


@pytest.fixture(autouse=True)
def staging_name(monkeypatch: pytest.MonkeyPatch) -> None:
    import dango.ingestion.staging_cleanup as staging_cleanup

    monkeypatch.setattr(staging_cleanup, "staging_dataset_name", lambda p, i: f"raw_x_staging_{i}")


class Packages:
    def __init__(self, started: dict[str, list[str]], marked: dict[str, list[str]]) -> None:
        self.started, self.marked = started, marked

    def list_packages(self) -> list[str]:
        return sorted(self.started)

    def list_started_jobs(self, load_id: str) -> list[str]:
        return self.started[load_id]

    def list_pending_transitions(self, load_id: str) -> list[str]:
        return self.marked.get(load_id, [])

    def load_schema(self, load_id: str) -> Schema:
        return schema()


def pipeline(started: dict[str, list[str]], marked: dict[str, list[str]] | None = None) -> Any:
    storage = SimpleNamespace(
        is_storage_ready=lambda: True, normalized_packages=Packages(started, marked or {})
    )
    return SimpleNamespace(_get_load_storage=lambda: storage)


def test_only_unmarked_append_and_merge_jobs_count() -> None:
    from dango.ingestion.possible_duplicates import resumed_jobs

    tables = ["log", "log__items", "log__items__tags", "events", "events__lines", "dims"]
    tables += ["_dlt_pipeline_state", "_dlt_loads"]
    found = resumed_jobs(pipeline({"1": [job(t) for t in tables]}))

    assert found.tables == {
        "log": {"1"},
        "log__items": {"1"},
        "log__items__tags": {"1"},
        "events": {"1"},
        "events__lines": {"1"},
    }
    # Each child table with its parent tables, nearest first, up to the root table
    assert found.parents == {
        "log__items": ["log"],
        "log__items__tags": ["log__items", "log"],
        "events__lines": ["events"],
    }
    # Merge tables (a child table has its root table's disposition), with dlt's staging schema
    assert found.merge == {"events": {"raw_x_staging_1"}, "events__lines": {"raw_x_staging_1"}}


def test_sql_merge_step_does_not_count() -> None:
    from dango.ingestion.possible_duplicates import resumed_jobs

    found = resumed_jobs(pipeline({"1": [job("events", "sql")]}))

    assert found.tables == {} and found.merge == {}


def test_merge_table_in_several_packages_names_each_staging_schema() -> None:
    from dango.ingestion.possible_duplicates import resumed_jobs

    found = resumed_jobs(pipeline({"1": [job("events")], "2": [job("events")]}))

    assert found.tables == {"events": {"1", "2"}}
    assert found.merge == {"events": {"raw_x_staging_1", "raw_x_staging_2"}}


def test_child_job_alone_counts_with_its_parents() -> None:
    from dango.ingestion.possible_duplicates import resumed_jobs

    found = resumed_jobs(pipeline({"1": [job("log__items__tags")]}))

    assert found.tables == {"log__items__tags": {"1"}}
    assert found.parents == {"log__items__tags": ["log__items", "log"]}


def test_job_with_a_done_marker_does_not_count() -> None:
    from dango.ingestion.possible_duplicates import resumed_jobs

    name = job("log").rsplit("/", 1)[1]
    found = resumed_jobs(pipeline({"1": [job("log")]}, {"1": [name]}))

    assert found.tables == {}


def test_jobs_of_several_packages_are_all_named() -> None:
    from dango.ingestion.possible_duplicates import resumed_jobs

    found = resumed_jobs(pipeline({"1": [job("log")], "2": [job("log")], "3": []}))

    assert found.tables == {"log": {"1", "2"}}


def test_no_load_storage_yet() -> None:
    from dango.ingestion.possible_duplicates import resumed_jobs

    storage = SimpleNamespace(is_storage_ready=lambda: False)
    assert resumed_jobs(SimpleNamespace(_get_load_storage=lambda: storage)).tables == {}
