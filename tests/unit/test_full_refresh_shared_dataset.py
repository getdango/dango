"""tests/unit/test_full_refresh_shared_dataset.py

Two sources can load into one dataset. A staged `--full-refresh` drops or empties tables of that
dataset, so it is refused when another source may write one of them (or Dango cannot tell which
tables it writes), and still runs when their tables differ. Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from dango.config.models import DataSource
from tests.factories.custom_dataset_projects import ids_in, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, pipelines_dir, project
from tests.factories.full_refresh_runs import (
    METHODS,
    entry_of,
    error_of,
    last_history,
    source_of,
)
from tests.factories.shared_dataset_runs import sync_tables

pytestmark = pytest.mark.unit

NATIVE = "dlt_native"
MINE = [1, 2, 3]
THEIRS = [101, 102, 103, 104]
FRESH = [1, 2, 3, 4, 5]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def shared_by(method: str) -> str:
    """The dataset of source `a`: a custom one, or `raw_a` for a registry source."""
    return "shared" if method == NATIVE else "raw_a"


def mine(method: str) -> DataSource:
    return source_of(method, "a", shared_by(method) if method == NATIVE else None)


def theirs(method: str, name: str = "b") -> DataSource:
    return source_of(NATIVE, name, shared_by(method))


def entries(method: str, *, enabled: bool = True) -> list[dict[str, Any]]:
    mine_entry = entry_of(method, "a", shared_by(method) if method == NATIVE else None)
    return [mine_entry, entry_of(NATIVE, "b", shared_by(method), enabled=enabled)]


def ok(summary: dict[str, Any]) -> None:
    assert summary["failed_count"] == 0, summary["failed_sources"]


def both_synced(
    root: Path, method: str, *, my_table: str = "events", their_table: str = "events"
) -> None:
    contents = {"a": {my_table: MINE}, "b": {their_table: THEIRS}}
    ok(sync_tables(root, [mine(method), theirs(method)], contents))


def refresh(
    root: Path, sources: list[DataSource], contents: dict[str, Any], **kwargs: Any
) -> dict[str, Any]:
    return sync_tables(root, sources, contents, full_refresh=True, **kwargs)


def overlap_refusal(dataset: str, tables: str = "events", other: str = "b") -> str:
    return (
        f"Source 'a' was not fully refreshed: it shares the dataset {dataset} with source "
        f"'{other}', which also writes the table(s) {tables}. A full refresh drops or empties "
        "those tables before reloading them with the rows of 'a' only. No data was dropped or "
        "loaded. Give each source its own dataset (dataset_name on a dlt_native source), then "
        "run the refresh again."
    )


def unknown_refusal(dataset: str, other: str = "b") -> str:
    return (
        f"Source 'a' was not fully refreshed: it shares the dataset {dataset} with source "
        f"'{other}', and Dango has no record of the tables '{other}' writes, so a full refresh "
        "of 'a' could remove its rows. No data was dropped or loaded. Give each source its own "
        "dataset (dataset_name on a dlt_native source), then run the refresh again."
    )


def assert_refused(root: Path, summary: dict[str, Any], message: str) -> None:
    assert error_of(summary, "a") == message
    entry = last_history(root, "a")
    assert entry["status"] == "failed" and entry["full_refresh"] is True
    assert " ".join(entry["error_message"].split()) == message


@pytest.mark.parametrize("method", METHODS)
class TestARefreshThatWouldRemoveAnotherSourcesRowsIsRefused:
    def test_a_shared_table_keeps_the_rows_of_both_and_other_sources_run(
        self, tmp_path: Path, method: str
    ) -> None:
        dataset = shared_by(method)
        root = project(tmp_path, "p", *entries(method), entry_of(NATIVE, "c"))
        both_synced(root, method)
        before = tables_by_schema(root)

        contents = {"a": {"events": FRESH}, "c": {"events": [7, 8]}}
        summary = refresh(root, [mine(method), source_of(NATIVE, "c")], contents)

        assert summary["success_sources"] == ["c"] and summary["failed_count"] == 1
        assert ids_in(root, dataset) == MINE + THEIRS
        assert ids_in(root, "raw_c") == [7, 8]
        after = tables_by_schema(root)
        after.pop("raw_c")
        assert after == before  # no staging schema left, nothing dropped
        assert_refused(root, summary, overlap_refusal(dataset))

    def test_a_disabled_sharer_still_blocks_it(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", *entries(method))
        both_synced(root, method)
        project(tmp_path, "p", *entries(method, enabled=False))

        summary = refresh(root, [mine(method)], {"a": {"events": FRESH}})

        assert ids_in(root, shared_by(method)) == MINE + THEIRS
        assert_refused(root, summary, overlap_refusal(shared_by(method)))

    def test_a_sharer_given_to_the_sync_but_not_in_sources_yml_blocks_it(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", *entries(method))
        both_synced(root, method)
        project(tmp_path, "p", entries(method)[0])

        contents = {"a": {"events": FRESH}, "b": {"events": []}}
        summary = refresh(root, [mine(method), theirs(method)], contents)

        assert ids_in(root, shared_by(method)) == MINE + THEIRS
        assert error_of(summary, "a") == overlap_refusal(shared_by(method))

    def test_a_sharer_with_no_local_record_blocks_it(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", *entries(method))
        both_synced(root, method, their_table="orders")
        shutil.rmtree(pipelines_dir() / "b")

        summary = refresh(root, [mine(method)], {"a": {"events": FRESH}})

        assert ids_in(root, shared_by(method)) == MINE
        assert ids_in(root, shared_by(method), "orders") == THEIRS
        assert_refused(root, summary, unknown_refusal(shared_by(method)))

    def test_a_sharer_only_ever_fully_refreshed_has_no_record(
        self, tmp_path: Path, method: str
    ) -> None:
        # A staged refresh loads through another pipeline: `b`'s own record stays empty
        root = project(tmp_path, "p", entries(method)[1])
        ok(refresh(root, [theirs(method)], {"b": {"orders": THEIRS}}))
        project(tmp_path, "p", *entries(method))
        ok(sync_tables(root, [mine(method)], {"a": {"events": MINE}}))

        summary = refresh(root, [mine(method)], {"a": {"events": FRESH}})

        assert error_of(summary, "a") == unknown_refusal(shared_by(method))
        assert ids_in(root, shared_by(method)) == MINE

    def test_a_record_made_in_another_project_folder_does_not_count(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", *entries(method))
        both_synced(root, method, their_table="orders")
        state = pipelines_dir() / "b" / "state.json"
        recorded = json.loads(state.read_text(encoding="utf-8"))
        recorded["_local"]["initial_cwd"] = str(tmp_path)
        state.write_text(json.dumps(recorded), encoding="utf-8")

        summary = refresh(root, [mine(method)], {"a": {"events": FRESH}})

        assert error_of(summary, "a") == unknown_refusal(shared_by(method))

    def test_a_table_the_refresh_would_only_empty_is_protected(
        self, tmp_path: Path, method: str
    ) -> None:
        # Without a local record of `a`, the refresh counts every table of the dataset as one it
        # may write, and with allow_empty_replace it empties those it did not reload
        root = project(tmp_path, "p", *entries(method))
        both_synced(root, method, their_table="orders")
        shutil.rmtree(pipelines_dir() / "a")

        summary = refresh(root, [mine(method)], {"a": {"events": FRESH}}, allow_empty_replace=True)

        assert ids_in(root, shared_by(method), "orders") == THEIRS
        assert ids_in(root, shared_by(method)) == MINE
        assert_refused(root, summary, overlap_refusal(shared_by(method), "orders"))

    def test_a_nested_table_both_write_is_named(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", *entries(method))
        contents = {"a": {"events": MINE}, "b": {"events": THEIRS}}
        ok(sync_tables(root, [mine(method), theirs(method)], contents, tags=True))

        summary = refresh(root, [mine(method)], {"a": {"events": FRESH}}, tags=True)

        assert error_of(summary, "a") == overlap_refusal(shared_by(method), "events, events__tags")


@pytest.mark.parametrize("method", METHODS)
class TestRefreshesThatAreSafeStillRun:
    def test_different_table_names_are_refreshed_and_the_other_rows_survive(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", *entries(method))
        both_synced(root, method, their_table="orders")

        summary = refresh(root, [mine(method)], {"a": {"events": FRESH}})

        ok(summary)
        assert ids_in(root, shared_by(method)) == FRESH
        assert ids_in(root, shared_by(method), "orders") == THEIRS

    def test_a_plain_sync_is_not_refused(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", *entries(method))
        both_synced(root, method)

        ok(sync_tables(root, [mine(method)], {"a": {"events": [9]}}))

        assert ids_in(root, shared_by(method)) == [*MINE, 9, *THEIRS]


class TestRewrittenDatasetNames:
    def run(self, root: Path, mine_dataset: str, their_dataset: str) -> dict[str, Any]:
        a, b = source_of(NATIVE, "a", mine_dataset), source_of(NATIVE, "b", their_dataset)
        ok(sync_tables(root, [a, b], {"a": {"events": MINE}, "b": {"events": THEIRS}}))
        return refresh(root, [a], {"a": {"events": FRESH}})

    def test_a_name_dlt_rewrites_to_the_same_dataset_is_found(self, tmp_path: Path) -> None:
        root = project(
            tmp_path,
            "p",
            entry_of(NATIVE, "a", "shared_set"),
            entry_of(NATIVE, "b", "Shared-Set"),
        )

        summary = self.run(root, "shared_set", "Shared-Set")

        assert error_of(summary, "a") == overlap_refusal("shared_set")
        assert ids_in(root, "shared_set") == MINE + THEIRS

    def test_it_is_found_with_dataset_name_normalization_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DESTINATION__DUCKDB__ENABLE_DATASET_NAME_NORMALIZATION", "false")
        root = project(
            tmp_path,
            "p",
            entry_of(NATIVE, "a", "Shared-Set"),
            entry_of(NATIVE, "b", "Shared-Set"),
        )

        summary = self.run(root, "Shared-Set", "Shared-Set")

        assert error_of(summary, "a") == overlap_refusal("Shared-Set")
        assert ids_in(root, "Shared-Set") == MINE + THEIRS
