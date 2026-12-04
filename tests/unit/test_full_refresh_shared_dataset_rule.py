"""tests/unit/test_full_refresh_shared_dataset_rule.py

In a dataset that sources share, a full refresh never replaces or empties a table that is already
there, whoever wrote it, also when it appears while the refresh runs; and the advice in the refusal
can be followed without losing rows. Real dlt + DuckDB.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from dango.config.models import DataSource
from dango.ingestion import file_refresh
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.shared_dataset import shared_dataset_refusal
from tests.factories.custom_dataset_projects import ids_in, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import (
    METHODS,
    entry_of,
    error_of,
    last_history,
    source_of,
    sync_all,
)
from tests.factories.shared_dataset_runs import (
    FILE_KINDS,
    file_entry_of,
    file_source,
    sync_tables,
    write_ids,
)

pytestmark = pytest.mark.unit

NATIVE = "dlt_native"
MINE = [1, 2, 3]
THEIRS = [101, 102, 103, 104]
ADDED = [201, 202]
FRESH = [1, 2, 3, 4, 5]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def shared_by(method: str) -> str:
    return "shared" if method == NATIVE else "raw_a"


def pair(tmp_path: Path, method: str = NATIVE) -> tuple[Path, DataSource, DataSource]:
    """Project with sources `a` (either sync method) and `b` loading into one dataset."""
    dataset = shared_by(method)
    own = dataset if method == NATIVE else None
    root = project(tmp_path, "p", entry_of(method, "a", own), entry_of(NATIVE, "b", dataset))
    return root, source_of(method, "a", own), source_of(NATIVE, "b", dataset)


def ok(summary: dict[str, Any]) -> None:
    assert summary["failed_count"] == 0, summary["failed_sources"]


def load(root: Path, source: DataSource, tables: dict[str, list[int]], **kwargs: Any) -> None:
    ok(sync_tables(root, [source], {source.name: tables}, **kwargs))


def refresh(root: Path, source: DataSource, tables: dict[str, list[int]]) -> dict[str, Any]:
    return sync_tables(root, [source], {source.name: tables}, full_refresh=True)


def create_table(root: Path, schema: str, table: str, ids: list[int]) -> None:
    """A write by another process."""
    values = ", ".join(f"({i})" for i in ids)
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    con.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    con.execute(f'CREATE TABLE "{schema}"."{table}" AS SELECT * FROM (VALUES {values}) t(id)')
    con.close()


def move_own(name: str, other: str) -> str:
    return (
        f"Give '{name}' a dataset_name of its own, then run `dango sync {name} --full-refresh` "
        f"so its history is loaded there. Check its rows there before any full refresh of "
        f"'{other}'."
    )


def move_other(name: str, other: str) -> str:
    return (
        f"'{name}' cannot change its dataset. Give '{other}' a dataset_name of its own, run "
        f"`dango sync {other} --full-refresh` so its history is loaded there, check its rows are "
        "all there, then run this refresh again."
    )


def refused(
    dataset: str, advice: str, tables: str = "events", name: str = "a", other: str = "b"
) -> str:
    return (
        f"Source '{name}' was not fully refreshed: it shares the dataset {dataset} with source "
        f"'{other}', and the table(s) {tables} already exist there. A full refresh drops or "
        f"empties them and reloads the rows of '{name}' only. No data was dropped or loaded. "
        f"{advice}"
    )


def synced_then_dropped(tmp_path: Path, method: str = NATIVE) -> tuple[Path, DataSource]:
    """`b` holds `orders`; `a` has synced `events`, and that table has since been dropped."""
    root, a, b = pair(tmp_path, method)
    load(root, b, {"orders": THEIRS})
    load(root, a, {"events": MINE})
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    con.execute(f'DROP TABLE "{shared_by(method)}".events')
    con.close()
    return root, a


def advice_for(method: str) -> str:
    return move_own("a", "b") if method == NATIVE else move_other("a", "b")


def other_added_events_then_i_wrote_into_it(
    tmp_path: Path, method: str, *, load_fails: bool = False
) -> tuple[Path, DataSource, list[int]]:
    """`b` creates `events` by a full refresh; then `a` syncs into it (or fails at load)."""
    root, a, b = pair(tmp_path, method)
    load(root, a, {"mine": MINE})
    load(root, b, {"orders": THEIRS})
    ok(refresh(root, b, {"orders": THEIRS, "events": ADDED}))
    if load_fails:
        with patch.object(
            DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("load failed")
        ):
            assert sync_tables(root, [a], {"a": {"events": MINE}})["failed_count"] == 1
        return root, a, ADDED
    load(root, a, {"events": MINE})
    return root, a, [*MINE, *ADDED]


@pytest.mark.parametrize("method", METHODS)
class TestATableThatExistsIsNeverReplaced:
    def test_one_both_sources_wrote(self, tmp_path: Path, method: str) -> None:
        root, a, before = other_added_events_then_i_wrote_into_it(tmp_path, method)

        summary = refresh(root, a, {"mine": FRESH, "events": FRESH})

        assert ids_in(root, shared_by(method)) == before
        assert error_of(summary, "a") == refused(
            shared_by(method), advice_for(method), "events, mine"
        )
        assert last_history(root, "a")["status"] == "failed"

    def test_one_a_failed_load_only_extracted(self, tmp_path: Path, method: str) -> None:
        root, a, before = other_added_events_then_i_wrote_into_it(tmp_path, method, load_fails=True)

        summary = refresh(root, a, {"mine": FRESH, "events": FRESH})

        assert ids_in(root, shared_by(method)) == before
        assert summary["failed_count"] == 1

    def test_one_created_while_the_refresh_was_loading(self, tmp_path: Path, method: str) -> None:
        root, a = synced_then_dropped(tmp_path, method)
        real = DltPipelineRunner._load_with_lock

        def another_process_writes_first(runner: Any, pipeline: Any, *args: Any) -> Any:
            if pipeline.pipeline_name.endswith("_fullrefresh_staging"):
                create_table(root, shared_by(method), "events", ADDED)
            return real(runner, pipeline, *args)

        with patch.object(DltPipelineRunner, "_load_with_lock", another_process_writes_first):
            summary = refresh(root, a, {"events": FRESH})

        assert ids_in(root, shared_by(method)) == ADDED
        assert error_of(summary, "a") == refused(shared_by(method), advice_for(method))
        assert not [name for name in tables_by_schema(root) if "fullrefresh" in name]


@pytest.mark.parametrize("kind", FILE_KINDS)
def test_a_file_source_does_not_drop_a_table_created_as_it_starts(
    tmp_path: Path, kind: str
) -> None:
    entry = entry_of(NATIVE, "a", "raw_f")
    root = project(tmp_path, "p", file_entry_of(kind, "f"), entry)
    load(root, source_of(NATIVE, "a", "raw_f"), {"mine": MINE})
    write_ids(root, "f", [200])
    real = file_refresh._connect

    def another_process_writes_first(path: Path, name: str, operation: str) -> Any:
        if operation.endswith("full-refresh-drop"):
            create_table(root, "raw_f", "f", ADDED)
        return real(path, name, operation)

    with patch.object(file_refresh, "_connect", another_process_writes_first):
        summary = sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True)

    assert ids_in(root, "raw_f", "f") == ADDED
    assert error_of(summary, "f") == refused("raw_f", move_other("f", "a"), "f", "f", "a")


class TestFollowingTheAdviceLosesNothing:
    """Incremental `events` (cursor = id): `b` has loaded 1..9, `a` 1..3, in one table."""

    def share(self, tmp_path: Path, method: str) -> tuple[Path, DataSource, str]:
        root, a, b = pair(tmp_path, method)
        ok(sync_all(root, [b], rows={"b": 9}))
        ok(sync_all(root, [a], rows={"a": 3}))
        summary = sync_all(root, [a], rows={"a": 3}, full_refresh=True)
        return root, a, error_of(summary, "a")

    def test_for_a_source_that_can_change_its_dataset(self, tmp_path: Path) -> None:
        root, _, message = self.share(tmp_path, NATIVE)
        both = sorted([*range(1, 10), 1, 2, 3])
        assert message == refused("shared", move_own("a", "b"))
        project(tmp_path, "p", entry_of(NATIVE, "a", "a_own"), entry_of(NATIVE, "b", "shared"))

        ok(sync_all(root, [source_of(NATIVE, "a", "a_own")], rows={"a": 3}, full_refresh=True))

        assert ids_in(root, "a_own") == MINE
        assert ids_in(root, "shared") == both

    def test_for_a_source_that_cannot(self, tmp_path: Path) -> None:
        root, a, message = self.share(tmp_path, "registry")
        assert message == refused("raw_a", move_other("a", "b"))
        project(tmp_path, "p", entry_of("registry", "a"), entry_of(NATIVE, "b", "b_own"))
        b = source_of(NATIVE, "b", "b_own")

        ok(sync_all(root, [b], rows={"b": 9}, full_refresh=True))
        assert ids_in(root, "b_own") == list(range(1, 10))
        ok(sync_all(root, [a], rows={"a": 3}, full_refresh=True))

        assert ids_in(root, "raw_a") == MINE
        assert ids_in(root, "b_own") == list(range(1, 10))


class TestWhatStillRuns:
    def test_tables_that_do_not_exist_yet_are_created(self, tmp_path: Path) -> None:
        root, a = synced_then_dropped(tmp_path)

        ok(refresh(root, a, {"events": FRESH}))

        assert ids_in(root, "shared") == FRESH
        assert ids_in(root, "shared", "orders") == THEIRS

    def test_a_dataset_of_one_source_is_refreshed_without_a_look_at_the_warehouse(
        self, tmp_path: Path
    ) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "a", "alone"), entry_of(NATIVE, "c"))
        a = source_of(NATIVE, "a", "alone")
        load(root, a, {"events": MINE})

        with patch("dango.ingestion.shared_dataset._query", side_effect=AssertionError):
            ok(refresh(root, a, {"events": FRESH}))

        assert ids_in(root, "alone") == FRESH


def test_a_warehouse_that_cannot_be_read_stops_the_refresh(tmp_path: Path) -> None:
    root, a, b = pair(tmp_path)
    load(root, b, {"orders": THEIRS})

    with patch("dango.ingestion.shared_dataset._query", side_effect=duckdb.IOException("locked")):
        summary = refresh(root, a, {"events": FRESH})

    assert error_of(summary, "a") == (
        "Source 'a' was not fully refreshed: it shares the dataset shared with source 'b', and "
        "the warehouse could not be read to see which tables are already there. No data was "
        "dropped or loaded. Run the refresh again."
    )


class TestTheCheckItself:
    def test_names_stored_in_another_case_are_found(self, tmp_path: Path) -> None:
        root, a, _ = pair(tmp_path)
        (root / "data").mkdir(parents=True)
        create_table(root, "Shared", "Events", ADDED)
        warehouse = root / "data" / "warehouse.duckdb"

        found = shared_dataset_refusal(root, "a", "shared", {"events"}, [a], warehouse)

        assert found == refused("shared", move_own("a", "b"))

    def test_a_warehouse_that_is_not_there_holds_no_table(self, tmp_path: Path) -> None:
        root, a, _ = pair(tmp_path)
        missing = tmp_path / "missing.duckdb"

        assert shared_dataset_refusal(root, "a", "shared", {"events"}, [a], missing) is None

    def test_when_neither_source_can_change_its_dataset(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p")
        (root / "data").mkdir(parents=True)
        create_table(root, "raw_b", "events", ADDED)
        sources = [source_of("registry", "a"), source_of("registry", "b")]
        warehouse = root / "data" / "warehouse.duckdb"

        found = shared_dataset_refusal(root, "a", "raw_b", {"events"}, sources, warehouse)

        assert found == refused(
            "raw_b",
            "Only a dlt_native source can set a dataset_name: give these sources names that lead "
            "to different datasets, and check their rows there before removing anything.",
        )
