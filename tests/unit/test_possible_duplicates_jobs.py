"""tests/unit/test_possible_duplicates_jobs.py

Which started load jobs count as possibly loading rows twice: root append tables only.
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
    s.update_table(new_table("events", write_disposition="merge"))
    s.update_table(new_table("dims", write_disposition="replace"))
    # dlt's own state table is a root append table too: its rows are dlt's, never warned of
    s.update_table(new_table("_dlt_pipeline_state", write_disposition="append"))
    return s


def job(table: str) -> str:
    return f"/load/normalized/1/started_jobs/{table}.abc123.0.insert_values.gz"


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


def test_only_unmarked_root_append_jobs_count() -> None:
    from dango.ingestion.possible_duplicates import resumed_append_jobs

    tables = ["log", "log__items", "events", "dims", "_dlt_pipeline_state", "_dlt_loads"]
    found = resumed_append_jobs(pipeline({"1": [job(t) for t in tables]}))

    assert found == {"log": {"1"}}


def test_job_with_a_done_marker_does_not_count() -> None:
    from dango.ingestion.possible_duplicates import resumed_append_jobs

    name = job("log").rsplit("/", 1)[1]
    found = resumed_append_jobs(pipeline({"1": [job("log")]}, {"1": [name]}))

    assert found == {}


def test_jobs_of_several_packages_are_all_named() -> None:
    from dango.ingestion.possible_duplicates import resumed_append_jobs

    found = resumed_append_jobs(pipeline({"1": [job("log")], "2": [job("log")], "3": []}))

    assert found == {"log": {"1", "2"}}


def test_no_load_storage_yet() -> None:
    from dango.ingestion.possible_duplicates import resumed_append_jobs

    storage = SimpleNamespace(is_storage_ready=lambda: False)
    assert resumed_append_jobs(SimpleNamespace(_get_load_storage=lambda: storage)) == {}
