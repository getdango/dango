"""tests/unit/test_shared_dataset_plain_sync.py

A13: in a dataset that sources share, a plain sync never replaces a table into which another
pipeline of the project (a configured source, or a removed one whose saved state stays) loaded rows,
and a full refresh never drops or empties one a removed source loaded rows into. Appending or
merging into such a table is not refused (sources may load into one table), and tables with
distinct names are never refused. Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from dango.config.models import DataSource
from dango.ingestion import shared_dataset
from dango.ingestion.dataset_writers import local_writers
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import ids_in, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, pipelines_dir, project
from tests.factories.full_refresh_runs import METHODS, entry_of, error_of, source_of
from tests.factories.shared_dataset_runs import move_other, move_own, sync_tables

pytestmark = pytest.mark.unit

NATIVE = "dlt_native"
MINE = [1, 2, 3]
THEIRS = [101, 102, 103, 104]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def shared_by(method: str) -> str:
    return "shared" if method == NATIVE else "raw_a"


def pair(tmp_path: Path, method: str = NATIVE) -> tuple[Path, DataSource, DataSource]:
    """Project with sources `a` (either sync method) and `b` (dlt_native) loading into one dataset."""
    dataset = shared_by(method)
    own = dataset if method == NATIVE else None
    root = project(tmp_path, "p", entry_of(method, "a", own), entry_of(NATIVE, "b", dataset))
    return root, source_of(method, "a", own), source_of(NATIVE, "b", dataset)


def sync(root: Path, source: DataSource, tables: dict[str, list[int]], **kw: Any) -> dict[str, Any]:
    return sync_tables(root, [source], {source.name: tables}, **kw)


def ok(summary: dict[str, Any]) -> None:
    assert summary["failed_count"] == 0, summary["failed_sources"]


def rows(root: Path, dataset: str) -> dict[str, Any]:
    return {
        table: ids_in(root, dataset, table)
        for table in tables_by_schema(root).get(dataset, [])
        if not table.startswith("_dlt")
    }


def remove_b(tmp_path: Path, method: str = NATIVE) -> None:
    """`dango source remove b`: the entry goes, b's tables and saved state stay."""
    own = shared_by(method) if method == NATIVE else None
    project(tmp_path, "p", entry_of(method, "a", own))


def refused_plain(dataset: str, who: str, advice: str, tables: str = "events") -> str:
    return (
        f"Source 'a' was not synced: this load replaces the table(s) {tables} in the dataset "
        f"{dataset}, and {who} loaded rows into them too. The load would remove those rows. "
        f"Nothing was written to the warehouse. {advice}"
    )


REMOVED_B = "the pipeline 'b', which no configured source uses (for example a removed source)"


def unclaimed(can_move: bool, root: Path) -> str:
    keep = (
        "To keep them where they are, give 'a' a dataset_name of its own, then run "
        "`dango sync a --full-refresh` so its history is loaded there. Otherwise copy"
        if can_move
        else "Copy"
    )
    return (
        f"{keep} the rows you want to keep into another schema, then delete the folder "
        f"{pipelines_dir(root) / 'b'} (only that pipeline's saved state: its rows stay in the "
        "warehouse) and run this again. If that pipeline was an earlier name of 'a', its rows are "
        "its own: delete the folder and run this again."
    )


class TestAReplaceLoadIntoAnotherSourcesTable:
    @pytest.mark.parametrize("method", METHODS)
    def test_is_refused_and_their_rows_stay(self, tmp_path: Path, method: str) -> None:
        root, a, b = pair(tmp_path, method)
        dataset = shared_by(method)
        ok(sync(root, b, {"events": THEIRS}))
        ok(sync(root, a, {"mine": [7]}, disposition="replace"))  # a has saved state to put back
        state = (pipelines_dir(root) / "a" / "state.json").read_bytes()

        summary = sync(root, a, {"events": MINE, "mine": [8]}, disposition="replace")

        advice = (
            move_own("a", "b")
            if method == NATIVE
            else move_other("a", "b").replace("run this refresh again", "sync 'a' again")
        )
        assert error_of(summary, "a") == refused_plain(dataset, "source 'b'", advice)
        assert rows(root, dataset) == {"events": THEIRS, "mine": [7]}
        assert (pipelines_dir(root) / "a" / "state.json").read_bytes() == state
        assert not list((pipelines_dir(root) / "a").glob("normalize/**/*.insert_values*"))

    def test_the_other_source_is_refused_too(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, a, {"events": MINE}, disposition="replace"))

        summary = sync(root, b, {"events": THEIRS}, disposition="replace")

        assert "Source 'b' was not synced: this load replaces the table(s) events" in error_of(
            summary, "b"
        )
        assert rows(root, "shared") == {"events": MINE}

    def test_of_a_merge_table_with_scd2_is_refused(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))
        scd2 = {"disposition": "merge", "strategy": "scd2"}

        summary = sync(root, a, {"events": MINE}, disposition=scd2)

        assert "this load replaces the table(s) events" in error_of(summary, "a")
        assert rows(root, "shared") == {"events": THEIRS}

    def test_a_first_sync_that_was_refused_does_not_block_the_owner(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, a, {"events": MINE}, disposition="replace"))
        assert sync(root, b, {"events": THEIRS}, disposition="replace")["failed_count"] == 1

        ok(sync(root, a, {"events": [1, 2]}, disposition="replace"))

        assert rows(root, "shared") == {"events": [1, 2]}

    def test_a_pipeline_that_never_loaded_there_does_not_count(self, tmp_path: Path) -> None:
        # b's first load failed: its kept package and local schema name `events`, but b has no
        # row in the warehouse, so a's own replace load goes on
        root, a, b = pair(tmp_path)
        ok(sync(root, a, {"events": MINE}, disposition="replace"))
        with patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("down")):
            assert sync(root, b, {"events": THEIRS})["failed_count"] == 1
        assert [w.pipeline for w in local_writers(root, "shared", ["a"])] == ["b"]

        ok(sync(root, a, {"events": [1, 2]}, disposition="replace"))

        assert rows(root, "shared") == {"events": [1, 2]}

    def test_the_advice_can_be_followed_without_losing_rows(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))
        assert sync(root, a, {"events": MINE}, disposition="replace")["failed_count"] == 1

        # "Give 'a' a dataset_name of its own, then run `dango sync a --full-refresh`"
        project(tmp_path, "p", entry_of(NATIVE, "a", "a_own"), entry_of(NATIVE, "b", "shared"))
        a_own = source_of(NATIVE, "a", "a_own")
        ok(sync(root, a_own, {"events": MINE}, disposition="replace", full_refresh=True))
        ok(sync(root, a_own, {"events": MINE}, disposition="replace"))

        assert rows(root, "a_own") == {"events": MINE}
        assert rows(root, "shared") == {"events": THEIRS}


class TestLoadsThatAreNotRefused:
    @pytest.mark.parametrize("disposition", ["replace", "merge", "append"])
    def test_tables_with_distinct_names(self, tmp_path: Path, disposition: str) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"orders": THEIRS}, disposition=disposition))
        ok(sync(root, a, {"events": MINE}, disposition=disposition))
        ok(sync(root, a, {"events": MINE}, disposition=disposition))

        assert rows(root, "shared")["orders"] == THEIRS

    @pytest.mark.parametrize("disposition", ["merge", "append"])
    def test_merge_or_append_into_one_table_mixes_rows_with_a_note(
        self, tmp_path: Path, disposition: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}, disposition=disposition))
        capsys.readouterr()

        ok(sync(root, a, {"events": MINE}, disposition=disposition))

        assert rows(root, "shared") == {"events": MINE + THEIRS}
        out = " ".join(capsys.readouterr().out.split())
        assert (
            "Source 'a' loads into the table(s) events of the dataset shared, and source 'b' "
            "loaded rows into them too: their rows are mixed, and rows with the same primary key "
            "overwrite each other."
        ) in out

    def test_a_source_whose_pipeline_was_renamed_is_not_its_own_sharer(
        self, tmp_path: Path
    ) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "a", "shared"))
        ok(sync(root, source_of(NATIVE, "a", "shared"), {"events": MINE}, disposition="replace"))
        renamed = entry_of(NATIVE, "a", "shared")
        renamed["dlt_native"]["pipeline_name"] = "a_v2"
        project(tmp_path, "p", renamed)
        a_v2 = source_of(NATIVE, "a", "shared").model_copy(deep=True)
        a_v2.dlt_native.pipeline_name = "a_v2"

        ok(sync(root, a_v2, {"events": [1, 2]}, disposition="replace"))

        assert rows(root, "shared") == {"events": [1, 2]}


class TestARemovedSourcesRows:
    @pytest.mark.parametrize("method", METHODS)
    def test_a_plain_replace_load_is_refused(self, tmp_path: Path, method: str) -> None:
        root, a, b = pair(tmp_path, method)
        dataset = shared_by(method)
        ok(sync(root, b, {"events": THEIRS}))
        remove_b(tmp_path, method)

        summary = sync(root, a, {"events": MINE}, disposition="replace")

        assert error_of(summary, "a") == refused_plain(
            dataset, REMOVED_B, unclaimed(method == NATIVE, root)
        )
        assert rows(root, dataset) == {"events": THEIRS}

    @pytest.mark.parametrize("method", METHODS)
    def test_a_full_refresh_does_not_drop_a_table_they_share(
        self, tmp_path: Path, method: str
    ) -> None:
        root, a, b = pair(tmp_path, method)
        dataset = shared_by(method)
        ok(sync(root, b, {"events": THEIRS}))
        ok(sync(root, a, {"events": MINE}))
        remove_b(tmp_path, method)

        summary = sync(root, a, {"events": [1, 2, 3, 4]}, full_refresh=True)

        assert error_of(summary, "a") == (
            f"Source 'a' was not fully refreshed: {REMOVED_B} loaded rows into the table(s) "
            f"events of the dataset {dataset}. A full refresh drops or empties them and reloads "
            f"the rows of 'a' only. No data was dropped or loaded. {unclaimed(method == NATIVE, root)}"
        )
        assert rows(root, dataset) == {"events": MINE + THEIRS}

    def test_a_full_refresh_without_saved_state_does_not_empty_their_table(
        self, tmp_path: Path
    ) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"orders": THEIRS}))
        ok(sync(root, a, {"events": MINE}))
        remove_b(tmp_path)
        shutil.rmtree(pipelines_dir(root) / "a")  # a now counts every table there as its own

        summary = sync(root, a, {"events": MINE}, full_refresh=True, allow_empty_replace=True)

        assert "loaded rows into the table(s) orders of the dataset shared" in error_of(
            summary, "a"
        )
        assert rows(root, "shared") == {"events": MINE, "orders": THEIRS}

    def test_a_full_refresh_of_other_tables_goes_on(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"orders": THEIRS}))
        ok(sync(root, a, {"events": MINE}))
        remove_b(tmp_path)

        ok(sync(root, a, {"events": [1, 2, 3, 4]}, full_refresh=True))

        assert rows(root, "shared") == {"events": [1, 2, 3, 4], "orders": THEIRS}

    def test_once_their_saved_state_is_deleted_the_refresh_runs(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))
        ok(sync(root, a, {"events": MINE}))
        remove_b(tmp_path)
        assert sync(root, a, {"events": MINE}, full_refresh=True)["failed_count"] == 1

        shutil.rmtree(pipelines_dir(root) / "b")  # the advice's last step

        ok(sync(root, a, {"events": [1, 2, 3, 4]}, full_refresh=True))
        assert rows(root, "shared") == {"events": [1, 2, 3, 4]}


class TestASourceThatMovedToAnotherDataset:
    def test_its_history_must_load_there_before_its_old_rows_go(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))
        ok(sync(root, a, {"events": MINE}))
        project(tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "b_own"))

        summary = sync(root, a, {"events": [1, 2, 3, 4]}, full_refresh=True)

        assert error_of(summary, "a").endswith(
            "No data was dropped or loaded. Source 'b' now loads into another dataset: run "
            "`dango sync b --full-refresh` so its history is loaded there, check its rows are "
            "all there, then run this refresh again."
        )
        # following it: b's history in its own dataset, then a's refresh runs
        b_own = source_of(NATIVE, "b", "b_own")
        ok(sync(root, b_own, {"events": THEIRS}, full_refresh=True))
        ok(sync(root, a, {"events": [1, 2, 3, 4]}, full_refresh=True))
        assert rows(root, "b_own") == {"events": THEIRS}
        assert rows(root, "shared") == {"events": [1, 2, 3, 4]}


class TestWhichPipelinesCount:
    def _b_loaded(self, tmp_path: Path) -> Path:
        root, _, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))
        return root

    def test_this_projects_pipeline_of_the_dataset(self, tmp_path: Path) -> None:
        root = self._b_loaded(tmp_path)
        found = local_writers(root, "SHARED", ["a"])
        assert [(w.pipeline, sorted(w.tables)) for w in found] == [("b", ["events"])]
        assert local_writers(root, "shared", ["B"]) == []  # own names in any case
        assert local_writers(root, "other", ["a"]) == []

    def test_not_another_projects_pipeline_or_a_state_backup(self, tmp_path: Path) -> None:
        root = self._b_loaded(tmp_path)
        backup = pipelines_dir(root) / "b_backup_20260101_000000"
        shutil.copytree(pipelines_dir(root) / "b", backup)
        state = pipelines_dir(root) / "b" / "state.json"
        data = json.loads(state.read_text(encoding="utf-8"))
        data["_local"]["initial_cwd"] = str(tmp_path)  # made in another folder
        state.write_text(json.dumps(data), encoding="utf-8")

        assert local_writers(root, "shared", ["a"]) == []

    def test_a_check_that_cannot_run_refuses_and_writes_nothing(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))

        with patch.object(shared_dataset, "load_tables", side_effect=OSError("unreadable")):
            summary = sync(root, a, {"orders": MINE}, disposition="replace")

        assert "Dango could not check whether this load would remove its rows" in error_of(
            summary, "a"
        )
        assert rows(root, "shared") == {"events": THEIRS}

    def test_without_another_pipeline_nothing_is_read(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "a", "alone"))
        a = source_of(NATIVE, "a", "alone")
        ok(sync(root, a, {"events": MINE}, disposition="replace"))

        with patch.object(shared_dataset, "load_tables", side_effect=AssertionError):
            ok(sync(root, a, {"events": [1, 2]}, disposition="replace"))

        assert rows(root, "alone") == {"events": [1, 2]}

    def test_an_interrupt_in_the_check_stops_the_sync(self, tmp_path: Path) -> None:
        root, a, b = pair(tmp_path)
        ok(sync(root, b, {"events": THEIRS}))

        with patch.object(shared_dataset, "load_tables", side_effect=KeyboardInterrupt):
            summary = sync(root, a, {"events": MINE}, disposition="replace")

        assert summary.get("interrupted") is True
        assert rows(root, "shared") == {"events": THEIRS}
