"""tests/unit/test_atomic_dlt_loads.py

A dlt sync whose write into a replace or merge table fails on every attempt keeps the old rows.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import duckdb
import pytest

from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.dlt_state_projects import isolate_home
from tests.factories.empty_guard_runs import sync

pytestmark = pytest.mark.unit

METHODS = ["dlt", "native"]
FIRST_EVENTS = [(1, "a"), (2, "a")]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def source(dims: list[int], events: list[tuple[int, str]]) -> Any:
    """Replace table `dims` (child table `dims__kids`) and merge table `events` (no child table)."""

    @dlt.resource(name="dims", write_disposition="replace")
    def dims_resource() -> Any:
        yield from ({"id": i, "v": f"d{i}", "kids": [{"k": i}]} for i in dims)

    @dlt.resource(name="events", write_disposition="merge", primary_key="id")
    def events_resource() -> Any:
        yield from ({"id": i, "v": v} for i, v in events)

    @dlt.source(name="ev")
    def src() -> Any:
        return dims_resource, events_resource

    return src()


def run(root: Path, method: str, data: Any) -> str:
    """The status of one sync; a sync that raises counts as failed."""
    try:
        return str(sync(DltPipelineRunner(root), method, "ev", data).get("status"))
    except Exception:
        return "failed"


def warehouse(root: Path) -> Path:
    return root / "data" / "warehouse.duckdb"


def rows(root: Path) -> dict[str, list[tuple[Any, ...]]]:
    con = duckdb.connect(str(warehouse(root)), read_only=True)
    try:
        return {
            "dims": sorted(con.execute("SELECT id FROM raw_ev.dims").fetchall()),
            "kids": sorted(con.execute("SELECT k FROM raw_ev.dims__kids").fetchall()),
            "events": sorted(con.execute("SELECT id, v FROM raw_ev.events").fetchall()),
        }
    finally:
        con.close()


def rebuild(root: Path, table: str, rule: str | None) -> None:
    """Re-create `raw_ev.<table>` with the same columns and rows, with the CHECK *rule* or none."""
    con = duckdb.connect(str(warehouse(root)))
    try:
        columns = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'raw_ev' AND table_name = ? ORDER BY ordinal_position",
            [table],
        ).fetchall()
        check = f", CHECK ({rule})" if rule else ""
        definition = ", ".join(f'"{name}" {kind}' for name, kind in columns) + check
        con.execute(f"CREATE TABLE raw_ev.{table}_new ({definition})")
        con.execute(f"INSERT INTO raw_ev.{table}_new SELECT * FROM raw_ev.{table}")
        con.execute(f"DROP TABLE raw_ev.{table}")
        con.execute(f"ALTER TABLE raw_ev.{table}_new RENAME TO {table}")
    finally:
        con.close()


def first_sync(tmp_path: Path, method: str) -> Path:
    root = tmp_path / "p"
    (root / "data").mkdir(parents=True)
    assert run(root, method, source([1, 2, 3], FIRST_EVENTS)) == "success"
    return root


BEFORE = {"dims": [(1,), (2,), (3,)], "kids": [(1,), (2,), (3,)], "events": FIRST_EVENTS}


@pytest.mark.parametrize("method", METHODS)
class TestAWriteThatAlwaysFails:
    def test_a_replace_table_and_its_child_table_keep_their_rows(
        self, tmp_path: Path, method: str
    ) -> None:
        root = first_sync(tmp_path, method)
        rebuild(root, "dims", "id < 100")
        new = source([1, 2, 100], FIRST_EVENTS)

        assert run(root, method, new) == "failed"
        assert rows(root) == BEFORE

        # the next sync retries the same rows and fails the same way
        assert run(root, method, source([1, 2, 100], FIRST_EVENTS)) == "failed"
        assert rows(root) == BEFORE

    def test_the_next_sync_after_the_cause_is_removed_loads_the_new_rows(
        self, tmp_path: Path, method: str
    ) -> None:
        root = first_sync(tmp_path, method)
        rebuild(root, "dims", "id < 100")
        assert run(root, method, source([1, 2, 100], FIRST_EVENTS)) == "failed"
        rebuild(root, "dims", None)

        assert run(root, method, source([1, 2, 100], FIRST_EVENTS)) == "success"

        after = rows(root)
        assert after["dims"] == [(1,), (2,), (100,)]
        assert after["kids"] == [(1,), (2,), (100,)]

    def test_a_merge_table_without_child_tables_keeps_its_rows(
        self, tmp_path: Path, method: str
    ) -> None:
        root = first_sync(tmp_path, method)
        rebuild(root, "events", "v <> 'bad'")

        assert run(root, method, source([1, 2, 3], [(1, "a"), (2, "bad"), (3, "c")])) == "failed"

        assert rows(root)["events"] == FIRST_EVENTS

    def test_a_dlt_setting_for_the_old_replace_strategy_does_not_undo_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        monkeypatch.setenv("DESTINATION__REPLACE_STRATEGY", "truncate-and-insert")
        root = first_sync(tmp_path, method)
        rebuild(root, "dims", "id < 100")

        assert run(root, method, source([1, 2, 100], FIRST_EVENTS)) == "failed"

        assert rows(root) == BEFORE


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("full_refresh", [False, True])
def test_every_pipeline_a_sync_loads_with_uses_staging_and_transactions(
    tmp_path: Path, method: str, full_refresh: bool
) -> None:
    """The plain sync, and the pipeline made again after a replace-only full refresh drops it.

    A staged full refresh of a merge source loads into its own schema with dlt's defaults, and
    swaps the tables in itself, so its staging pipeline is not checked here.
    """
    root = tmp_path / "p"
    (root / "data").mkdir(parents=True)
    made: list[Any] = []
    real = dlt.pipeline

    def record(*args: Any, **kwargs: Any) -> Any:
        made.append(kwargs["destination"])
        return real(*args, **kwargs)

    with patch("dango.ingestion.dlt_runner.dlt.pipeline", side_effect=record):
        result = sync(
            DltPipelineRunner(root), method, "ev", replace_only(), full_refresh=full_refresh
        )
    assert result["status"] == "success", result

    # a full refresh drops the pipeline and makes it again
    assert len(made) == (2 if full_refresh else 1)
    for destination in made:
        assert destination.config_params.get("replace_strategy") == "insert-from-staging"
        assert destination.capabilities().supports_transactions is True


def replace_only() -> Any:
    """A source with only the replace table `dims` (a full refresh of it drops the pipeline)."""

    @dlt.resource(name="dims", write_disposition="replace")
    def dims_resource() -> Any:
        yield from ({"id": i} for i in (1, 2, 3))

    @dlt.source(name="ev")
    def src() -> Any:
        return dims_resource

    return src()
