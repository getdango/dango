"""tests/unit/test_db_clean_kept_schemas.py

A schema with a dlt record is kept as a whole while `db clean` keeps anything in it, so a source
added again still syncs (real dlt, real DuckDB, real CLI).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import dlt
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import ids_in
from tests.factories.dlt_state_projects import (
    entry,
    isolate_home,
    named_source,
    project,
    write_sources,
)
from tests.factories.empty_guard_runs import resource, sync
from tests.factories.ownership_runs import cleaned, raw_tables, sql

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def events_source(disposition: str, rows: int) -> Any:
    """Source `b` with `events` ids 1..rows; `append` is incremental, so ids never repeat."""
    if disposition == "append":
        return named_source("b", rows)

    @dlt.source(name="b")
    def _src() -> Any:
        data = [{"id": i} for i in range(1, rows + 1)]
        hints = {"primary_key": "id"} if disposition == "merge" else {}
        return resource("events", data, disposition, **hints)

    return _src()


def synced(root: Path, disposition: str, rows: int) -> list[int] | str:
    """One normal sync of `b`; the ids then in `raw_b.events`."""
    result = sync(DltPipelineRunner(root), "native", "b", events_source(disposition, rows))
    assert result["status"] == "success", result
    return ids_in(root, "raw_b")


def removed_with_a_hand_made_table(root: Path, disposition: str, schema: str) -> None:
    """`b` synced twice and removed, then the user's own table added to `schema`."""
    write_sources(root, entry("b"))
    synced(root, disposition, 4)
    synced(root, disposition, 5)
    write_sources(root)
    sql(root, f"CREATE TABLE {schema}.my_own AS SELECT 1 AS id")


@pytest.mark.parametrize(
    "disposition,schema",
    [
        ("append", "raw_b"),
        ("merge", "raw_b"),
        ("replace", "raw_b"),
        ("merge", "raw_b_staging"),
    ],
)
def test_a_source_added_again_after_a_partial_clean_syncs_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disposition: str, schema: str
) -> None:
    root = project(tmp_path, "p1")
    removed_with_a_hand_made_table(root, disposition, schema)
    kept = raw_tables(root)[schema]

    output = cleaned(root, monkeypatch)

    assert raw_tables(root)[schema] == kept
    assert "--full-refresh" not in output
    write_sources(root, entry("b"))
    assert synced(root, disposition, 8) == list(range(1, 9))
    assert synced(root, disposition, 9) == list(range(1, 10))
    assert ids_in(root, schema, "my_own") == [1]


@pytest.mark.parametrize("schema", ["raw_b", "raw_b_staging"])
def test_the_kept_line_names_the_table_and_removing_it_lets_the_rest_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schema: str
) -> None:
    root = project(tmp_path, "p1")
    removed_with_a_hand_made_table(root, "merge", schema)

    output = cleaned(root, monkeypatch)

    assert f'DROP TABLE "{schema}"."my_own"' in output
    assert f"until {schema}.my_own is removed" in output
    assert "a later 'dango db clean' then removes them" in output
    sql(root, f"DROP TABLE {schema}.my_own")

    cleaned(root, monkeypatch)

    assert raw_tables(root) == {}


def test_the_raw_schema_with_a_record_is_kept_as_a_whole_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = project(tmp_path, "p1", entry("b", dataset_name="raw"))
    result = sync(
        DltPipelineRunner(root),
        "native",
        "b",
        named_source("b", 3),
        native={"dataset_name": "raw"},
    )
    assert result["status"] == "success", result
    write_sources(root)
    sql(root, "CREATE TABLE raw.loose AS SELECT 1 AS id")
    before = raw_tables(root)

    output = cleaned(root, monkeypatch)

    assert raw_tables(root) == before
    assert "Kept raw.events: dlt's record in raw stays" in output
    assert "until raw.loose" not in output


@pytest.mark.parametrize(
    "stored", ["not json", '{"tables": {"events": {}}}'], ids=["unreadable", "does-not-list-itself"]
)
def test_a_lost_record_is_not_promised_a_later_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    root = project(tmp_path, "p1")
    removed_with_a_hand_made_table(root, "merge", "raw_b")
    sql(root, f"UPDATE raw_b._dlt_version SET schema = '{stored}'")
    before = raw_tables(root)["raw_b"]

    output = cleaned(root, monkeypatch)

    assert raw_tables(root)["raw_b"] == before
    assert "a later 'dango db clean'" not in output
