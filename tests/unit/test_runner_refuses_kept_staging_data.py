"""tests/unit/test_runner_refuses_kept_staging_data.py

A load that makes dlt use the schema `<dataset>_staging` is refused while that schema holds anything but dlt's own merge staging (a removed source's kept data, tables made by hand).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.custom_dataset_projects import ids_in, plant, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, project, write_sources
from tests.factories.empty_guard_runs import extract_setup_fails_once, sync
from tests.factories.full_refresh_runs import (
    METHODS,
    entry_of,
    error_of,
    last_history,
    source_of,
    sync_all,
)
from tests.factories.refresh_cursor_runs import events, source

pytestmark = pytest.mark.unit

ONE_TO_FIVE = [1, 2, 3, 4, 5]
ONE_TO_NINE = list(range(1, 10))
# the runner method behind each of `full_refresh_runs.METHODS`
RUNNER_METHOD = {"dlt_native": "native", "registry": "dlt"}
NOTHING_WRITTEN = "Nothing was written to the warehouse"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def merge(root: Path, method: str, *names: str, **kwargs: Any) -> dict[str, Any]:
    """A merge sync (real `run_sync`) of the sources *names*."""
    names = names or ("a",)
    return sync_all(root, [source_of(method, n) for n in names], disposition="merge", **kwargs)


def removed_source(tmp_path: Path, method: str, **kwargs: Any) -> Path:
    """A project where source `a_staging` was synced (ids 1..9) and then removed, its data kept."""
    root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, "a_staging"))
    summary = sync_all(root, [source_of(method, "a_staging")], rows={"a_staging": 9}, **kwargs)
    assert summary["success_sources"] == ["a_staging"], summary
    write_sources(root, entry_of(method, "a"))
    return root


def execute(root: Path, *statements: str) -> None:
    (root / "data").mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"))
    try:
        for statement in statements:
            con.execute(statement)
    finally:
        con.close()


def drop(root: Path, schema: str = "raw_a_staging") -> None:
    execute(root, f'DROP SCHEMA "{schema}" CASCADE')


def assert_refused(summary: dict[str, Any], schema: str = "raw_a_staging", name: str = "a") -> str:
    assert name not in summary["success_sources"], summary
    error = error_of(summary, name)
    assert f"Source '{name}' was not synced" in error
    assert schema in error
    assert NOTHING_WRITTEN in error
    return error


def last_values(name: str = "a") -> list[Any]:
    """Every incremental `last_value` in the pipeline's local dlt state."""
    found: list[Any] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            found.extend(v for k, v in node.items() if k == "last_value")
            for value in node.values():
                walk(value)

    walk(dlt.attach(name).state)
    return found


def pending(name: str = "a") -> list[str]:
    pipeline = dlt.attach(name)
    return [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]


@pytest.mark.parametrize("method", METHODS)
class TestAMergeSyncIsRefused:
    def test_the_kept_data_of_a_removed_source_is_not_overwritten(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], method: str
    ) -> None:
        root = removed_source(tmp_path, method)

        summary = merge(root, method)

        error = assert_refused(summary)
        assert "events" in error
        assert "drop the schema raw_a_staging" in error
        assert ids_in(root, "raw_a_staging") == ONE_TO_NINE
        assert "raw_a" not in tables_by_schema(root)
        history = last_history(root, "a")
        assert history["status"] == "failed"
        assert NOTHING_WRITTEN in history["error_message"]
        assert NOTHING_WRITTEN in " ".join(capsys.readouterr().out.split())

    def test_data_only_a_full_refresh_ever_loaded_is_not_dropped(
        self, tmp_path: Path, method: str
    ) -> None:
        """Such a schema holds the data tables only: no `_dlt_version`, no `_dlt_loads`."""
        root = removed_source(tmp_path, method, disposition="merge", full_refresh=True)
        assert tables_by_schema(root)["raw_a_staging"] == ["events"]

        assert_refused(merge(root, method))

        assert ids_in(root, "raw_a_staging") == ONE_TO_NINE

    @pytest.mark.parametrize("kind", ["TABLE", "VIEW"])
    def test_a_schema_you_made_is_not_dropped(self, tmp_path: Path, method: str, kind: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        execute(
            root,
            "CREATE SCHEMA raw_a_staging",
            f"CREATE {kind} raw_a_staging.mine AS SELECT 7 AS id",
        )

        assert "mine" in assert_refused(merge(root, method))

        assert ids_in(root, "raw_a_staging", "mine") == [7]
        assert tables_by_schema(root)["raw_a_staging"] == ["mine"]

    def test_after_the_schema_is_dropped_every_row_is_loaded(
        self, tmp_path: Path, method: str
    ) -> None:
        """The refused run leaves neither a package nor an advanced cursor behind."""
        root = project(tmp_path, "p", entry_of(method, "a"))
        plant(root, "raw_a_staging", ["mine"])
        assert_refused(merge(root, method))
        assert pending() == []
        drop(root)

        assert merge(root, method)["success_sources"] == ["a"]

        assert ids_in(root, "raw_a") == ONE_TO_FIVE

    def test_a_later_refusal_leaves_the_incremental_position(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        assert merge(root, method, rows={"a": 3})["success_sources"] == ["a"]
        plant(root, "raw_a_staging", ["mine"])
        assert_refused(merge(root, method, rows={"a": 6}))
        assert ids_in(root, "raw_a") == [1, 2, 3]
        assert pending() == []
        drop(root)

        assert merge(root, method, rows={"a": 6})["success_sources"] == ["a"]

        assert ids_in(root, "raw_a") == [1, 2, 3, 4, 5, 6]

    def test_when_this_runs_packages_are_unknown_they_and_their_state_stay(
        self, tmp_path: Path, method: str
    ) -> None:
        """dlt cannot say the ids and the listing fails: restoring the old state while the
        package stays would load rows 4-6 twice."""
        root = project(tmp_path, "p", entry_of(method, "a"))
        assert merge(root, method, rows={"a": 3})["success_sources"] == ["a"]
        plant(root, "raw_a_staging", ["mine"])
        with (
            extract_setup_fails_once(),
            patch("dango.ingestion.dlt_runner._listed", return_value=None),
            patch("dango.ingestion.dlt_runner.time.sleep"),
        ):
            assert_refused(merge(root, method, rows={"a": 6}))
        assert len(pending()) == 1
        assert last_values() == [6]  # the state that matches the kept package
        drop(root)

        assert merge(root, method, rows={"a": 6})["success_sources"] == ["a"]

        assert ids_in(root, "raw_a") == [1, 2, 3, 4, 5, 6]  # each once

    def test_without_a_state_backup_the_extracted_rows_are_kept(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        plant(root, "raw_a_staging", ["mine"])
        with patch.object(DltPipelineRunner, "_backup_dlt_state", return_value=None):
            assert_refused(merge(root, method))
        assert len(pending()) == 1
        drop(root)

        assert merge(root, method)["success_sources"] == ["a"]

        assert ids_in(root, "raw_a") == ONE_TO_FIVE

    def test_when_the_package_cannot_be_deleted_it_and_its_state_stay(
        self, tmp_path: Path, method: str
    ) -> None:
        """The undo stays written down: the next sync finishes it first, so rows 4-6 load once."""
        root = project(tmp_path, "p", entry_of(method, "a"))
        assert merge(root, method, rows={"a": 3})["success_sources"] == ["a"]
        plant(root, "raw_a_staging", ["mine"])
        with patch("dango.ingestion.dlt_runner._waiting_storages", side_effect=OSError("locked")):
            assert_refused(merge(root, method, rows={"a": 6}))
        assert len(pending()) == 1
        (backup,) = Path(dlt.attach("a").working_dir).parent.glob("a_backup_*")
        assert (backup / "undo.json").exists()
        drop(root)

        assert merge(root, method, rows={"a": 6})["success_sources"] == ["a"]
        assert not backup.exists()

        assert ids_in(root, "raw_a") == [1, 2, 3, 4, 5, 6]  # each once

    def test_the_other_sources_still_run(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, "b"))
        plant(root, "raw_a_staging", ["mine"])

        summary = merge(root, method, "a", "b")

        assert_refused(summary)
        assert summary["success_sources"] == ["b"]
        assert ids_in(root, "raw_b") == ONE_TO_FIVE
        assert ids_in(root, "raw_a_staging", "mine") == [1]

    def test_a_replace_sync(self, tmp_path: Path, method: str) -> None:
        """A replace table loads into the staging schema first, then into the live table."""
        root = removed_source(tmp_path, method)

        error = assert_refused(sync_all(root, [source_of(method, "a")], disposition="replace"))

        assert "drop the schema raw_a_staging, then sync again" in error
        assert ids_in(root, "raw_a_staging") == ONE_TO_NINE

    def test_a_replace_that_inserts_from_staging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        root = removed_source(tmp_path, method)
        monkeypatch.setenv("DESTINATION__REPLACE_STRATEGY", "insert-from-staging")

        assert_refused(sync_all(root, [source_of(method, "a")], disposition="replace"))

        assert ids_in(root, "raw_a_staging") == ONE_TO_NINE

    def test_a_setting_for_this_pipeline_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        root = removed_source(tmp_path, method)
        monkeypatch.setenv("A__DESTINATION__REPLACE_STRATEGY", "insert-from-staging")

        assert_refused(sync_all(root, [source_of(method, "a")], disposition="replace"))

        assert ids_in(root, "raw_a_staging") == ONE_TO_NINE

    def test_a_package_that_cannot_be_checked_is_not_loaded(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))

        with patch(
            "dango.ingestion.staging_cleanup._staging_schemas_of_load",
            side_effect=RuntimeError("cannot tell"),
        ):
            summary = merge(root, method)

        assert summary["success_sources"] == []
        assert "cannot tell" in error_of(summary, "a")
        assert "raw_a" not in tables_by_schema(root)

    def test_a_schema_that_cannot_be_read(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        plant(root, "raw_a_staging", ["_dlt_version"])

        with patch(
            "dango.ingestion.staging_cleanup._tables_in", side_effect=duckdb.IOException("no")
        ):
            summary = merge(root, method)

        error = assert_refused(summary, "staging schema")
        assert "could not check" in error
        assert "then sync again" in error
        assert "raw_a" not in tables_by_schema(root)

    def test_ctrl_c_during_the_check_stops_the_sync(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, "b"))
        plant(root, "raw_a_staging", ["_dlt_version"])

        with patch(
            "dango.ingestion.staging_cleanup._tables_in",
            side_effect=duckdb.InterruptException("INTERRUPT Error: Interrupted!"),
        ):
            summary = merge(root, method, "a", "b")

        assert summary["interrupted"] is True, summary
        assert summary["interrupted_source"] == "a"
        assert summary["success_sources"] == []
        assert last_history(root, "a")["status"] == "interrupted"
        assert not {"raw_a", "raw_b"} & set(tables_by_schema(root))


class TestTheSchemaDltReallyUses:
    @pytest.mark.parametrize(
        ("dataset", "staging"),
        [("analytics", "analytics_staging"), ("Raw-Dash", "raw_dash_staging")],
    )
    def test_a_custom_or_rewritten_dataset_name(
        self, tmp_path: Path, dataset: str, staging: str
    ) -> None:
        root = project(tmp_path, "p", entry_of("dlt_native", "a", dataset))
        plant(root, staging, ["mine"])

        summary = sync_all(root, [source_of("dlt_native", "a", dataset)], disposition="merge")

        assert_refused(summary, staging)
        assert tables_by_schema(root)[staging] == ["mine"]


def two_resources(runner: DltPipelineRunner, method: str, *resources: Any) -> dict[str, Any]:
    return sync(runner, RUNNER_METHOD[method], "ev", source(*resources))


def table(name: str, disposition: str, count: int) -> Any:
    return events(count, disposition=disposition, incremental=False, key=True, table=name)


@pytest.mark.parametrize("method", METHODS)
class TestWhatCountsAsUsingTheStagingSchema:
    def test_a_merge_table_without_new_rows_still_does(self, tmp_path: Path, method: str) -> None:
        """dlt sets up the staging schema for every merge table it knows, with rows or without."""
        runner = DltPipelineRunner(project(tmp_path, "p", entry_of(method, "ev")))
        first = two_resources(runner, method, table("keyed", "merge", 3), table("log", "append", 3))
        assert first["status"] == "success"
        drop(runner.project_root, "raw_ev_staging")
        plant(runner.project_root, "raw_ev_staging", ["mine"])

        result = two_resources(
            runner, method, table("keyed", "merge", 0), table("log", "append", 4)
        )

        assert result["status"] == "failed"
        assert NOTHING_WRITTEN in result["error"]
        assert tables_by_schema(runner.project_root)["raw_ev_staging"] == ["mine"]
        assert len(ids_in(runner.project_root, "raw_ev", "log")) == 3

    def test_a_package_an_earlier_failed_merge_left(self, tmp_path: Path, method: str) -> None:
        runner = DltPipelineRunner(project(tmp_path, "p", entry_of(method, "ev")))
        with (
            patch.object(DltPipelineRunner, "_load_with_lock", side_effect=RuntimeError("lf")),
            pytest.raises(RuntimeError, match="lf"),
        ):
            two_resources(runner, method, table("keyed", "merge", 3))
        older = pending("ev")
        assert len(older) == 1
        plant(runner.project_root, "raw_ev_staging", ["mine"])

        # The newer package's schema says append; only the older one says merge.
        result = two_resources(runner, method, table("keyed", "append", 3))

        assert result["status"] == "failed"
        assert pending("ev") == older
        assert tables_by_schema(runner.project_root)["raw_ev_staging"] == ["mine"]


def test_the_retry_without_a_failing_resource_is_refused_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = DltPipelineRunner(project(tmp_path, "p", entry_of("registry", "ev")))
    plant(runner.project_root, "raw_ev_staging", ["mine"])

    @dlt.resource(name="broken", write_disposition="append")
    def broken() -> Any:
        raise ValueError("resource: broken")  # the wording the runner reads the name from
        yield {}

    with patch("dango.ingestion.dlt_runner.time.sleep"):
        result = two_resources(runner, "registry", table("keyed", "merge", 3), broken)

    assert "Retrying without failing resource" in capsys.readouterr().out
    assert result["status"] == "failed"
    assert NOTHING_WRITTEN in result["error"]
    assert tables_by_schema(runner.project_root) == {"raw_ev_staging": ["mine"]}


@contextmanager
def broken_at(step: str, error: type[BaseException]) -> Iterator[None]:
    """A load that stops in dlt's DuckDB client at *step*."""
    from dlt.destinations.impl.duckdb.duck import DuckDbClient

    with patch.object(DuckDbClient, step, side_effect=error("cut")):
        yield


@pytest.mark.parametrize("method", METHODS)
class TestANormalProjectIsNeverRefused:
    def test_repeated_merge_syncs_over_the_staging_schema_they_left(
        self, tmp_path: Path, method: str
    ) -> None:
        """Through the runner alone: no end-of-sync cleanup, so the staging schema stays."""
        runner = DltPipelineRunner(project(tmp_path, "p", entry_of(method, "ev")))
        for count in (3, 5, 7):
            result = two_resources(runner, method, table("keyed", "merge", count))
            assert result["status"] == "success", result
        assert "_dlt_version" in tables_by_schema(runner.project_root)["raw_ev_staging"]
        assert ids_in(runner.project_root, "raw_ev", "keyed") == [1, 2, 3, 4, 5, 6, 7]

    @pytest.mark.parametrize("step", ["update_stored_schema", "complete_load"])
    @pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
    def test_after_a_failed_or_interrupted_merge_load(
        self, tmp_path: Path, method: str, step: str, error: type[BaseException]
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        with broken_at(step, error):
            assert merge(root, method)["success_sources"] == []

        for _ in range(2):
            summary = merge(root, method)
            assert summary["success_sources"] == ["a"], summary

        assert ids_in(root, "raw_a") == ONE_TO_FIVE

    def test_after_a_full_refresh_and_changes_of_write_disposition(
        self, tmp_path: Path, method: str
    ) -> None:
        runner = DltPipelineRunner(project(tmp_path, "p", entry_of(method, "ev")))
        runs = [
            ("merge", False),
            ("merge", True),
            ("merge", False),
            ("append", False),
            ("replace", False),
            ("merge", False),
        ]
        for disposition, full_refresh in runs:
            result = sync(
                runner,
                RUNNER_METHOD[method],
                "ev",
                source(table("keyed", disposition, 5)),
                full_refresh=full_refresh,
            )
            assert result["status"] == "success", (disposition, full_refresh, result)

    def test_a_merge_table_that_never_had_rows(self, tmp_path: Path, method: str) -> None:
        """dlt leaves the staging schema alone for a table it has never received data for."""
        runner = DltPipelineRunner(project(tmp_path, "p", entry_of(method, "ev")))
        plant(runner.project_root, "raw_ev_staging", ["mine"])

        @dlt.resource(
            name="keyed",
            write_disposition="merge",
            primary_key="id",
            columns={"id": {"data_type": "bigint"}},
        )
        def never() -> Any:
            yield []  # an empty page puts the table in the schema, a bare return would not

        result = two_resources(runner, method, never, table("log", "append", 3))

        assert result["status"] == "success", result
        assert tables_by_schema(runner.project_root)["raw_ev_staging"] == ["mine"]

    def test_an_empty_staging_schema(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        execute(root, "CREATE SCHEMA raw_a_staging")

        assert merge(root, method)["success_sources"] == ["a"]

    def test_a_load_that_does_not_use_the_staging_schema(self, tmp_path: Path, method: str) -> None:
        root = removed_source(tmp_path, method)

        summary = sync_all(root, [source_of(method, "a")], disposition="append")

        assert summary["success_sources"] == ["a"], summary
        assert ids_in(root, "raw_a_staging") == ONE_TO_NINE

    def test_a_full_refresh_stages_elsewhere(self, tmp_path: Path, method: str) -> None:
        root = removed_source(tmp_path, method)

        summary = merge(root, method, full_refresh=True)

        assert summary["success_sources"] == ["a"], summary
        assert ids_in(root, "raw_a") == ONE_TO_FIVE
        assert ids_in(root, "raw_a_staging") == ONE_TO_NINE
