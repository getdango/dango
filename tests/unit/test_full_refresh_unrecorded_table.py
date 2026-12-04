"""tests/unit/test_full_refresh_unrecorded_table.py

In a dataset that sources share, a full refresh replaces or empties a table that is already there
only when it is in the refreshing source's own record: the other source's record can lack tables
it wrote. Real dlt + DuckDB.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from dango.config.models import DataSource
from dango.ingestion.shared_dataset import shared_dataset_refusal
from tests.factories.custom_dataset_projects import ids_in
from tests.factories.dlt_state_projects import isolate_home, pipelines_dir, project
from tests.factories.full_refresh_runs import METHODS, entry_of, error_of, last_history, source_of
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
ADDED = [7, 8, 9]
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


def unrecorded(dataset: str, table: str = "events", name: str = "a", other: str = "b") -> str:
    return (
        f"Source '{name}' was not fully refreshed: it shares the dataset {dataset} with source "
        f"'{other}', and the table(s) {table} already there are not in Dango's record of what "
        f"'{name}' writes, so they may hold another source's rows. No data was dropped or loaded. "
        "Give each source its own dataset (dataset_name on a dlt_native source), then run the "
        "refresh again."
    )


@pytest.mark.parametrize("method", METHODS)
class TestATableThatIsNotInTheRefreshingSourcesRecord:
    def test_one_the_other_source_added_by_a_full_refresh_keeps_its_rows(
        self, tmp_path: Path, method: str
    ) -> None:
        root, a, b = pair(tmp_path, method)
        load(root, a, {"mine": MINE})
        load(root, b, {"orders": THEIRS})
        ok(refresh(root, b, {"orders": THEIRS, "events": ADDED}))

        summary = refresh(root, a, {"mine": FRESH, "events": FRESH})

        assert ids_in(root, shared_by(method)) == ADDED
        assert ids_in(root, shared_by(method), "mine") == MINE
        assert error_of(summary, "a") == unrecorded(shared_by(method))
        entry = last_history(root, "a")
        assert entry["status"] == "failed" and entry["full_refresh"] is True

    def test_one_that_left_the_other_sources_record_keeps_its_rows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        # `b` replaces its tables; a full refresh without `events` leaves the table in place
        root, a, b = pair(tmp_path, method)
        root.mkdir(exist_ok=True)
        monkeypatch.chdir(root)  # as `dango sync`: dlt notes the folder when it resets the state
        load(root, a, {"mine": MINE})
        load(root, b, {"orders": THEIRS, "events": ADDED}, replacing=["b"])
        ok(sync_tables(root, [b], {"b": {"orders": THEIRS}}, replacing=["b"], full_refresh=True))
        assert ids_in(root, shared_by(method)) == ADDED

        summary = refresh(root, a, {"mine": FRESH, "events": FRESH})

        assert ids_in(root, shared_by(method)) == ADDED
        assert error_of(summary, "a") == unrecorded(shared_by(method))

    def test_one_it_added_by_its_own_full_refresh_is_refused_the_next_time(
        self, tmp_path: Path, method: str
    ) -> None:
        root, a, b = pair(tmp_path, method)
        load(root, a, {"mine": MINE})
        load(root, b, {"orders": THEIRS})
        ok(refresh(root, a, {"mine": MINE, "events": ADDED}))

        summary = refresh(root, a, {"mine": FRESH, "events": FRESH})

        assert ids_in(root, shared_by(method)) == ADDED
        assert error_of(summary, "a") == unrecorded(shared_by(method))

    def test_recorded_tables_and_new_ones_are_still_refreshed(
        self, tmp_path: Path, method: str
    ) -> None:
        root, a, b = pair(tmp_path, method)
        load(root, a, {"mine": MINE})
        load(root, b, {"orders": THEIRS})

        ok(refresh(root, a, {"mine": FRESH, "events": ADDED}))

        assert ids_in(root, shared_by(method), "mine") == FRESH
        assert ids_in(root, shared_by(method)) == ADDED
        assert ids_in(root, shared_by(method), "orders") == THEIRS


def test_a_dataset_of_one_source_needs_no_record(tmp_path: Path) -> None:
    root = project(tmp_path, "p", entry_of(NATIVE, "a", "alone"))
    a = source_of(NATIVE, "a", "alone")
    load(root, a, {"events": MINE})
    shutil.rmtree(pipelines_dir() / "a")

    ok(refresh(root, a, {"events": FRESH}))

    assert ids_in(root, "alone") == FRESH


def test_a_recorded_table_in_another_case_is_recognised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEMA__NAMING", "direct")
    root, a, b = pair(tmp_path)
    load(root, a, {"Events": MINE})
    load(root, b, {"orders": THEIRS})

    ok(refresh(root, a, {"Events": FRESH}))

    assert ids_in(root, "shared", "Events") == FRESH


def test_an_unrecorded_table_in_another_case_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEMA__NAMING", "direct")
    root, a, b = pair(tmp_path)
    load(root, a, {"mine": MINE})
    load(root, b, {"orders": THEIRS})
    ok(refresh(root, b, {"orders": THEIRS, "Events": ADDED}))

    summary = refresh(root, a, {"Events": FRESH})

    assert error_of(summary, "a") == unrecorded("shared", "Events")
    assert ids_in(root, "shared", "Events") == ADDED


def test_a_dataset_stored_in_another_case_is_read(tmp_path: Path) -> None:
    # `a` never synced, so it has no record of its own either
    root, a, b = pair(tmp_path)
    load(root, b, {"orders": THEIRS})
    warehouse = tmp_path / "other.duckdb"
    con = duckdb.connect(str(warehouse))
    con.execute('CREATE SCHEMA "Shared"')
    con.execute('CREATE TABLE "Shared".events (id INTEGER)')
    con.close()

    refusal = shared_dataset_refusal(root, "a", "shared", {"events"}, [a], warehouse)

    assert refusal == unrecorded("shared")
    missing = tmp_path / "missing.duckdb"
    assert shared_dataset_refusal(root, "a", "shared", {"events"}, [a], missing) is None


def test_a_warehouse_that_cannot_be_read_stops_the_refresh(tmp_path: Path) -> None:
    root, a, b = pair(tmp_path)
    load(root, a, {"events": MINE})
    load(root, b, {"orders": THEIRS})

    with patch("dango.ingestion.shared_dataset._query", side_effect=duckdb.IOException("locked")):
        summary = refresh(root, a, {"events": FRESH})

    assert error_of(summary, "a") == (
        "Source 'a' was not fully refreshed: it shares the dataset shared with source 'b', and "
        "the warehouse could not be read to see which tables are already there. No data was "
        "dropped or loaded. Run the refresh again."
    )
    assert ids_in(root, "shared") == MINE


@pytest.mark.parametrize("kind", FILE_KINDS)
class TestAFileSourceThatNeverLoadedItsTable:
    def added_by_a_full_refresh(self, tmp_path: Path, kind: str) -> Path:
        """`a` loads table `f` of `raw_f` by full refresh; the file source `f` comes later."""
        entry = entry_of(NATIVE, "a", "raw_f")
        root = project(tmp_path, "p", entry)
        a = source_of(NATIVE, "a", "raw_f")
        load(root, a, {"mine": MINE})
        ok(refresh(root, a, {"mine": MINE, "f": ADDED}))
        project(tmp_path, "p", file_entry_of(kind, "f"), entry)
        write_ids(root, "f", [200])
        return root

    def test_its_full_refresh_does_not_drop_it(self, tmp_path: Path, kind: str) -> None:
        root = self.added_by_a_full_refresh(tmp_path, kind)

        summary = sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True)

        assert ids_in(root, "raw_f", "f") == ADDED
        assert error_of(summary, "f") == unrecorded("raw_f", "f", name="f", other="a")

    def test_its_first_full_refresh_runs_when_the_table_is_not_there(
        self, tmp_path: Path, kind: str
    ) -> None:
        entry = entry_of(NATIVE, "a", "raw_f")
        root = project(tmp_path, "p", file_entry_of(kind, "f"), entry)
        load(root, source_of(NATIVE, "a", "raw_f"), {"mine": MINE})
        write_ids(root, "f", [200])

        ok(sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True))

        assert ids_in(root, "raw_f", "f") == [200]
        assert ids_in(root, "raw_f", "mine") == MINE
