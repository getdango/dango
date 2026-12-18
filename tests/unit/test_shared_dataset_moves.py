"""tests/unit/test_shared_dataset_moves.py

A13, after review (PR-919-r1): the protection of another source's rows in a shared dataset holds when
that source moves to a dataset of its own and syncs plainly (F1), when the project folder is moved
(F2); an unreadable sources.yml gives neutral advice (F4); and dlt's refresh modes count as replacing
(F5). Real dlt + DuckDB.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from dango.config.loader import ConfigLoader
from dango.ingestion import dataset_writers
from dango.ingestion.dataset_writers import load_tables
from dango.ingestion.moved_source import moved_source_refusal
from tests.factories.custom_dataset_projects import tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import entry_of, error_of, source_of
from tests.unit.test_shared_dataset_plain_sync import ok, pair, rows, sync

pytestmark = pytest.mark.unit

NATIVE = "dlt_native"
MINE = [1, 2, 3]
THEIRS = [101, 102, 103, 104]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


class TestASourceThatMovedAndSyncsPlainly:
    """F1: b (incremental) leaves `shared` for `b_own`; its old rows are its only history."""

    def _moved(self, tmp_path: Path) -> tuple[Path, Any, Any, list[int]]:
        root, a, b = pair(tmp_path)
        store = list(THEIRS)
        ok(sync(root, b, {"events": store}, incremental=True))
        project(tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "b_own"))
        return root, a, source_of(NATIVE, "b", "b_own"), store

    def test_its_plain_sync_is_refused_until_it_is_fully_refreshed(self, tmp_path: Path) -> None:
        root, a, b_own, store = self._moved(tmp_path)
        store.append(105)

        for _ in range(2):  # the refused run leaves the saved dataset as it was
            summary = sync(root, b_own, {"events": store}, incremental=True)
            assert error_of(summary, "b") == (
                "Source 'b' was not synced: its dataset_name changed from shared to b_own, and "
                "shared, which source 'a' also loads into, still holds its table(s) events: the "
                "only copy of the rows it loaded so far. A plain sync would load only new rows "
                "into b_own, and a later replace or full refresh of the other source could then "
                "remove the old ones. Nothing was loaded. Run `dango sync b --full-refresh` "
                "first: it loads all of its rows into b_own (or set dataset_name back to shared)."
            )
        assert sync(root, a, {"events": MINE}, disposition="replace")["failed_count"] == 1
        assert sync(root, a, {"events": MINE}, full_refresh=True)["failed_count"] == 1
        assert rows(root, "shared") == {"events": THEIRS}

        # following it: b's whole history in b_own, then a may replace its table
        ok(sync(root, b_own, {"events": store}, incremental=True, full_refresh=True))
        store.append(106)
        ok(sync(root, b_own, {"events": store}, incremental=True))
        ok(sync(root, a, {"events": MINE}, disposition="replace"))
        assert rows(root, "b_own") == {"events": [*THEIRS, 105, 106]}
        assert rows(root, "shared") == {"events": MINE}

    def test_the_registry_method_checks_it_too(self, tmp_path: Path) -> None:
        # `a` was a dlt_native source in `shared`; it is now a registry source (dataset raw_a)
        root, a, b = pair(tmp_path)
        ok(sync(root, a, {"events": MINE}, incremental=True))
        ok(sync(root, b, {"events": THEIRS}))
        project(tmp_path, "p", entry_of("registry", "a"), entry_of(NATIVE, "b", "shared"))

        summary = sync(root, source_of("registry", "a"), {"events": MINE}, incremental=True)

        assert error_of(summary, "a").startswith(
            "Source 'a' was not synced: its dataset_name changed from shared to raw_a, and "
            "shared, which source 'b' also loads into, still holds its table(s) events"
        )
        assert rows(root, "shared") == {"events": [*MINE, *THEIRS]}
        assert "raw_a" not in tables_by_schema(root)

    def test_a_source_that_stays_is_not_refused(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}, incremental=True))
        ok(sync(root, b, {"events": [*THEIRS, 105]}, incremental=True))
        assert rows(root, "shared") == {"events": [*THEIRS, 105]}


class TestAnUnsharedDatasetMove:
    """OOS-1 of PR-919: moving an incremental source out of a dataset nobody else uses must not
    silently leave the new dataset without its history."""

    def _moved(self, tmp_path: Path, to: str = "b_own", **kw: Any) -> tuple[Path, Any, list[int]]:
        root = project(tmp_path, "p", entry_of(NATIVE, "b", "alone"))
        store = list(THEIRS)
        ok(sync(root, source_of(NATIVE, "b", "alone"), {"events": store}, **kw))
        project(tmp_path, "p", entry_of(NATIVE, "b", to))
        return root, source_of(NATIVE, "b", to), store

    def test_an_incremental_source_is_refused_until_it_is_fully_refreshed(
        self, tmp_path: Path
    ) -> None:
        root, b_own, store = self._moved(tmp_path, incremental=True)
        store.append(105)

        for _ in range(2):  # a refusal changes nothing
            summary = sync(root, b_own, {"events": store}, incremental=True)
            assert error_of(summary, "b") == (
                "Source 'b' was not synced: its dataset_name changed from alone to b_own, and "
                "alone still holds its table(s) events. A plain sync continues from the saved "
                "position and would load only new rows into b_own, which would then lack the "
                "rows loaded so far. Nothing was loaded. Run `dango sync b --full-refresh` "
                "first: it loads all of its rows into b_own (or set dataset_name back to alone)."
            )
        assert "b_own" not in tables_by_schema(root)

        ok(sync(root, b_own, {"events": store}, incremental=True, full_refresh=True))
        store.append(106)
        ok(sync(root, b_own, {"events": store}, incremental=True))
        assert rows(root, "b_own") == {"events": [*THEIRS, 105, 106]}

    def test_the_saved_state_is_read_from_the_project_folder(self, tmp_path: Path) -> None:
        root, b_own, store = self._moved(tmp_path, incremental=True)
        assert (root / ".dlt" / "pipelines" / "b" / "state.json").is_file()
        assert dataset_writers.saved_incremental_tables(root, "b", "ev") == {"events"}
        assert dataset_writers.saved_incremental_tables(root, "b", "other") == frozenset()
        assert error_of(sync(root, b_own, {"events": store}, incremental=True), "b")

    def test_setting_the_dataset_back_clears_it(self, tmp_path: Path) -> None:
        root, b_own, store = self._moved(tmp_path, incremental=True)
        assert error_of(sync(root, b_own, {"events": store}, incremental=True), "b")
        project(tmp_path, "p", entry_of(NATIVE, "b", "alone"))
        ok(sync(root, source_of(NATIVE, "b", "alone"), {"events": [*store, 105]}, incremental=True))
        assert rows(root, "alone") == {"events": [*THEIRS, 105]}

    def test_the_registry_method_checks_it_too(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "a", "alone"))
        ok(sync(root, source_of(NATIVE, "a", "alone"), {"events": MINE}, incremental=True))
        project(tmp_path, "p", entry_of("registry", "a"))

        summary = sync(root, source_of("registry", "a"), {"events": MINE}, incremental=True)

        assert error_of(summary, "a").startswith(
            "Source 'a' was not synced: its dataset_name changed from alone to raw_a, and alone "
            "still holds its table(s) events."
        )

    def test_a_replace_only_source_is_not_refused_and_reloads_everything(
        self, tmp_path: Path
    ) -> None:
        root, b_own, store = self._moved(tmp_path, disposition="replace")
        ok(sync(root, b_own, {"events": store}, disposition="replace"))
        assert rows(root, "b_own") == {"events": THEIRS}

    def test_a_replace_only_source_leaving_a_shared_dataset_is_not_refused(
        self, tmp_path: Path
    ) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}, disposition="replace"))
        project(tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "b_own"))
        ok(sync(root, source_of(NATIVE, "b", "b_own"), {"events": THEIRS}, disposition="replace"))
        assert rows(root, "b_own") == {"events": THEIRS}

    def test_a_merge_keyed_table_with_a_cursor_is_refused(self, tmp_path: Path) -> None:
        root, b_own, store = self._moved(tmp_path, incremental=True, disposition="merge")
        summary = sync(root, b_own, {"events": store}, incremental=True, disposition="merge")
        assert "still holds its table(s) events" in error_of(summary, "b")

    def test_an_scd2_table_is_refused(self, tmp_path: Path) -> None:
        scd2 = {"disposition": "merge", "strategy": "scd2"}
        root, b_own, store = self._moved(tmp_path, disposition=scd2)
        summary = sync(root, b_own, {"events": store}, disposition=scd2)
        assert "still holds its table(s) events" in error_of(summary, "b")

    @pytest.mark.parametrize("disposition", ["append", "merge"])
    def test_a_table_without_a_cursor_reloads_everything_and_is_not_refused(
        self, tmp_path: Path, disposition: str
    ) -> None:
        root, b_own, store = self._moved(tmp_path, disposition=disposition)
        ok(sync(root, b_own, {"events": store}, disposition=disposition))
        assert rows(root, "b_own") == {"events": THEIRS}

    def test_a_source_whose_only_load_was_a_staged_refresh_is_not_refused(
        self, tmp_path: Path
    ) -> None:
        # accepted: its local schema lists no table yet (same root cause as A13 F3)
        root = project(tmp_path, "p", entry_of(NATIVE, "b", "alone"))
        b = source_of(NATIVE, "b", "alone")
        ok(sync(root, b, {"events": THEIRS}, incremental=True, full_refresh=True))
        project(tmp_path, "p", entry_of(NATIVE, "b", "b_own"))
        ok(sync(root, source_of(NATIVE, "b", "b_own"), {"events": [*THEIRS, 5]}, incremental=True))

    def test_a_first_sync_is_not_refused(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "b", "b_own"))
        ok(sync(root, source_of(NATIVE, "b", "b_own"), {"events": THEIRS}, incremental=True))

    def test_a_case_only_change_is_not_refused(self, tmp_path: Path) -> None:
        root, b_own, store = self._moved(tmp_path, to="ALONE", incremental=True)
        store.append(105)
        ok(sync(root, b_own, {"events": store}, incremental=True))

    def test_an_old_dataset_without_its_tables_is_not_refused(self, tmp_path: Path) -> None:
        import duckdb

        root, b_own, store = self._moved(tmp_path, incremental=True)
        conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
        conn.execute("DROP SCHEMA alone CASCADE")
        conn.close()
        ok(sync(root, b_own, {"events": store}, incremental=True))

    def test_sources_sharing_a_pipeline_name_are_not_refused(self, tmp_path: Path) -> None:
        # c shares the pipeline name `b` and loads into `alone`: the saved state is c's too
        root, b_own, _ = self._moved(tmp_path, incremental=True)
        c = source_of(NATIVE, "c", "alone")
        c.dlt_native.pipeline_name = "b"
        args = (root, "b", "b", dataset_writers.saved_dataset(root, "b"), "b_own")
        assert moved_source_refusal(*args, [b_own], lambda: root / "data" / "warehouse.duckdb")
        assert (
            moved_source_refusal(*args, [b_own, c], lambda: root / "data" / "warehouse.duckdb")
            is None
        )


def test_a_cursorless_table_in_a_shared_old_dataset_is_still_refused(tmp_path: Path) -> None:
    """Shared: its old rows are the only copy, whether or not it saved a position (base rule)."""
    root, a, b = pair(tmp_path)
    ok(sync(root, a, {"events": MINE}))
    ok(sync(root, b, {"events": THEIRS}))
    project(tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "b_own"))

    summary = sync(root, source_of(NATIVE, "b", "b_own"), {"events": THEIRS})

    assert "which source 'a' also loads into, still holds its table(s) events" in error_of(
        summary, "b"
    )


def _shape(kind: str, store: list[int]) -> Any:
    """b's dlt source with its position kept in an unusual place (the position decides what loads)."""
    import dlt

    if kind == "source_state":

        @dlt.resource(name="events", write_disposition="append")
        def events_a() -> Any:
            state = dlt.current.source_state()
            last = state.get("last", 0)
            yield from [{"id": i} for i in store if i > last]
            state["last"] = max(store)

        @dlt.source(name="ev")
        def src_a() -> Any:
            return events_a

        return src_a()
    if kind == "parent_cursor":

        @dlt.resource(name="listing", selected=False)
        def listing(c: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
            yield from [{"id": i} for i in store]

        @dlt.transformer(data_from=listing, name="events", write_disposition="append")
        def events_b(item: Any) -> Any:
            yield {"id": item["id"]}

        @dlt.source(name="ev")
        def src_b() -> Any:
            return listing, events_b

        return src_b()

    @dlt.resource(name="events", write_disposition="append")  # a bare resource, no source
    def events_c(c: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from [{"id": i} for i in store]

    return events_c


SHAPES = ["source_state", "parent_cursor", "bare_resource"]


@pytest.mark.parametrize("kind", SHAPES)
class TestPositionsKeptInUnusualPlaces:
    """PR-926 r2 B1/B2: the position is not under `resources.<table>` of the schema."""

    def _sync(self, root: Path, name: str, dataset: str, kind: str, store: list[int], **kw: Any):
        b = source_of(NATIVE, name, dataset)
        return sync(root, b, {"events": []}, custom={name: lambda: _shape(kind, store)}, **kw)

    def test_unshared_old_dataset(self, tmp_path: Path, kind: str) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "b", "old"))
        store = [1, 2, 3, 4]
        ok(self._sync(root, "b", "old", kind, store))
        project(tmp_path, "p", entry_of(NATIVE, "b", "b_new"))
        store.append(5)

        summary = self._sync(root, "b", "b_new", kind, store)

        assert "still holds its table(s) events" in error_of(summary, "b")
        assert "b_new" not in tables_by_schema(root)
        ok(self._sync(root, "b", "b_new", kind, store, full_refresh=True))
        assert rows(root, "b_new") == {"events": [1, 2, 3, 4, 5]}
        if kind == "bare_resource":
            return  # a bare resource's plain sync after a full refresh repeats a row (out of scope)
        store.append(6)
        ok(self._sync(root, "b", "b_new", kind, store))
        assert rows(root, "b_new") == {"events": [1, 2, 3, 4, 5, 6]}

    def test_shared_old_dataset(self, tmp_path: Path, kind: str) -> None:
        root, a, _ = pair(tmp_path)
        store = [1, 2, 3, 4]
        ok(self._sync(root, "b", "shared", kind, store))
        ok(sync(root, a, {"events": [100, 101]}))
        project(tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "b_new"))
        store.append(5)

        summary = self._sync(root, "b", "b_new", kind, store)

        assert "which source 'a' also loads into, still holds its table(s) events" in error_of(
            summary, "b"
        )
        assert sync(root, a, {"events": [100]}, full_refresh=True)["failed_count"] == 1
        assert [1, 2, 3, 4] == [i for i in rows(root, "shared")["events"] if i < 100]


class TestAMovedProjectFolder:
    """F2: dlt records the folder a pipeline was made in once; moving the project keeps the rule."""

    def test_a_configured_sharers_rows_stay_protected(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))
        moved = tmp_path / "p_renamed"
        shutil.move(str(root), str(moved))

        summary = sync(moved, a, {"events": MINE}, disposition="replace")

        assert "and source 'b' loaded rows into them too" in error_of(summary, "a")
        assert rows(moved, "shared") == {"events": THEIRS}

    def test_another_projects_removed_pipeline_still_does_not_count(self, tmp_path: Path) -> None:
        # a pipeline no configured source uses must still have been made in this folder
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))
        project(tmp_path, "p", entry_of(NATIVE, "a", "shared"))
        moved = tmp_path / "p_renamed"
        shutil.move(str(root), str(moved))

        assert dataset_writers.local_writers(moved, "shared", ["a"], ["a"]) == []
        assert [w.pipeline for w in dataset_writers.local_writers(moved, "shared", ["a"], ["b"])]


def test_an_unreadable_sources_yml_gives_no_advice_to_delete_a_folder(tmp_path: Path) -> None:
    """F4."""
    root, a, b = pair(tmp_path)
    ok(sync(root, b, {"events": THEIRS}))
    real = ConfigLoader.load_sources_config

    def broken_in_the_check(self: ConfigLoader) -> Any:
        import traceback

        if any(frame.name == "plain_load_check" for frame in traceback.extract_stack()):
            raise ValueError("sources.yml broken mid-sync")
        return real(self)

    with patch.object(ConfigLoader, "load_sources_config", broken_in_the_check):
        summary = sync(root, a, {"events": MINE}, disposition="replace")

    assert error_of(summary, "a") == (
        "Source 'a' was not synced: this load replaces the table(s) events in the dataset shared, "
        "and another pipeline loaded rows into them too. .dango/sources.yml could not be read, so "
        "Dango cannot tell which source that is. Nothing was written to the warehouse. Fix the "
        "file and sync again."
    )
    assert rows(root, "shared") == {"events": THEIRS}


class TestLoadTablesReadsDltRefreshModes:
    """F5: a package whose state drops or truncates tables replaces them, whatever it writes."""

    @staticmethod
    def pipeline(state: dict[str, Any]) -> Any:
        def job(table: str) -> Any:
            return SimpleNamespace(job_file_info=SimpleNamespace(table_name=table))

        tables = {
            "events": {"write_disposition": "append"},
            "events__tags": {"parent": "events"},
            "orders": {"write_disposition": "merge"},
            "other": {"write_disposition": "append"},
        }
        info = SimpleNamespace(
            schema=SimpleNamespace(tables=tables), jobs={"new_jobs": [job("other")]}
        )
        return SimpleNamespace(
            list_normalized_load_packages=lambda: ["1"],
            get_load_package_info=lambda load_id: info,
            get_load_package_state=lambda load_id: state,
        )

    def test_truncated_and_dropped_tables_are_replaced(self) -> None:
        state = {"truncated_tables": ["events"], "dropped_tables": [{"name": "orders"}]}

        found = load_tables(self.pipeline(state))

        assert found.removes == {"events", "events__tags", "orders"}
        assert found.adds == {"other"}

    def test_without_a_refresh_mode_nothing_is_replaced(self) -> None:
        found = load_tables(self.pipeline({}))

        assert found.removes == set() and found.adds == {"other"}
