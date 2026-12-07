"""tests/unit/test_possible_duplicates_refresh.py

A successful full refresh clears the warning only for the tables it reloaded; the rest stay warned.
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories import failure_cases as fc
from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.empty_guard_runs import sync as sync_method
from tests.unit.test_possible_duplicates_kill import (
    follow,
    kill,
    message_queries,
    prepared,
    record,
)

pytestmark = pytest.mark.unit

RECORD = Path(".dango") / "state" / "possible_duplicates" / f"{scenarios.NAME}.json"
SCENARIO = {"native": "native-incremental-plain-sync", "dlt": "dlt-incremental-plain-sync"}


def warned_log(tmp_path: Path, method: str) -> Path:
    """A project whose append table ``log`` holds rows twice and is warned of (nothing else)."""
    name = SCENARIO[method]
    project = prepared(tmp_path, name)
    kill(project, name, "log", "run", workers=1)
    assert follow(project, name)["status"] == "success"
    saved = record(project)
    assert saved is not None and list(saved["tables"]) == ["log"]
    return project


def source_of(
    *resources: str, data: dict[str, Any] | None = None, replace: tuple[str, ...] = ()
) -> Any:
    """The scenario's source, narrowed to *resources* when any are given (as ``resources:`` does).

    *replace* names resources the user switched to ``write_disposition: replace``.
    """
    source = scenarios._source(data or scenarios.NOW, scenarios.INCREMENTAL)
    for name in replace:
        source.resources[name].apply_hints(write_disposition="replace")
    return source.with_resources(*resources) if resources else source


def not_staged() -> Any:
    """Fail the run if it takes the staged reload instead of the replace-only path."""
    return patch.object(
        DltPipelineRunner, "_full_refresh_via_staging", side_effect=AssertionError("staged path")
    )


def full_refresh(
    project: Path,
    *resources: str,
    data: dict[str, Any] | None = None,
    replace: tuple[str, ...] = (),
    allow_empty_replace: bool | None = None,
) -> dict[str, Any]:
    """A successful ``run_source`` full refresh (dlt_native), of only *resources* when given."""
    config = DataSource(
        name=scenarios.NAME,
        type=SourceType.DLT_NATIVE,
        dlt_native=DltNativeConfig(
            source_module="fixture_module", source_function="make", function_kwargs={}
        ),
    )
    module = types.SimpleNamespace(make=lambda: source_of(*resources, data=data, replace=replace))
    import importlib

    real_import = importlib.import_module

    def _import(name: str, *args: Any, **kwargs: Any) -> Any:
        return module if name == "fixture_module" else real_import(name, *args, **kwargs)

    with (
        fc.in_project(project),
        patch("dango.ingestion.dlt_runner.importlib.import_module", side_effect=_import),
    ):
        result = DltPipelineRunner(project).run_source(
            config, full_refresh=True, allow_empty_replace=allow_empty_replace
        )
    assert result["status"] == "success", result.get("error")
    return result


def log_ids(project: Path) -> list[int]:
    """Every ``id`` in the ``log`` table, in order (a doubled row shows up twice)."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        rows = con.execute(f'SELECT id FROM "{scenarios.SCHEMA}"."log" ORDER BY id').fetchall()
    finally:
        con.close()
    return [r[0] for r in rows]


def doubled_log_rows(project: Path) -> list[tuple[Any, int]]:
    """What the message's query for ``log`` finds."""
    (query,) = [q for q in message_queries(project) if f'"{scenarios.SCHEMA}"."log"' in q]
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return con.execute(query).fetchall()
    finally:
        con.close()


def test_refresh_of_another_resource_keeps_the_warning(tmp_path: Path) -> None:
    project = warned_log(tmp_path, "native")

    result = full_refresh(project, "events")

    saved = record(project)
    assert saved is not None and list(saved["tables"]) == ["log"]
    assert result["possible_duplicates"] == [f"{scenarios.SCHEMA}.log"]
    # Nothing reloaded "log": its doubled rows (ids 6-8) are still there, and the query finds them
    rows = doubled_log_rows(project)
    assert len(rows) == 3 and {copies for _, copies in rows} == {2}


def test_refresh_of_the_warned_table_clears_the_warning(tmp_path: Path) -> None:
    project = warned_log(tmp_path, "native")
    full_refresh(project, "events")

    result = full_refresh(project, "log")

    assert record(project) is None
    assert "possible_duplicates" not in result


def test_refresh_of_the_whole_source_clears_the_warning(tmp_path: Path) -> None:
    project = warned_log(tmp_path, "native")

    result = full_refresh(project)

    assert record(project) is None
    assert "possible_duplicates" not in result


def test_replace_only_refresh_of_the_switched_table_clears_the_warning(tmp_path: Path) -> None:
    # The user switched every resource to replace: the refresh takes the replace-only path
    project = warned_log(tmp_path, "native")

    with not_staged():
        result = full_refresh(project, replace=("events", "log"))

    assert record(project) is None
    assert "possible_duplicates" not in result
    assert log_ids(project) == list(range(1, 9))  # rewritten: no row twice


def test_replace_only_refresh_of_another_resource_keeps_the_warning(tmp_path: Path) -> None:
    project = warned_log(tmp_path, "native")

    with not_staged():
        result = full_refresh(project, "events", replace=("events",))

    saved = record(project)
    assert saved is not None and list(saved["tables"]) == ["log"]
    assert result["possible_duplicates"] == [f"{scenarios.SCHEMA}.log"]
    rows = doubled_log_rows(project)
    assert len(rows) == 3 and {copies for _, copies in rows} == {2}


def test_refresh_that_empties_the_warned_table_clears_the_warning(tmp_path: Path) -> None:
    # The source sends no "log" rows any more; the refresh empties the table (allowed by the flag)
    project = warned_log(tmp_path, "native")

    result = full_refresh(project, data={**scenarios.NOW, "log": []}, allow_empty_replace=True)

    assert log_ids(project) == []
    assert record(project) is None
    assert "possible_duplicates" not in result


@pytest.mark.parametrize("method", sorted(SCENARIO))
@pytest.mark.parametrize(
    ("resources", "reloaded"), [(("events",), ["events"]), ((), ["events", "log"])]
)
def test_full_refresh_names_the_tables_it_reloaded(
    tmp_path: Path, method: str, resources: tuple[str, ...], reloaded: list[str]
) -> None:
    # Both sync methods hand the full refresh to the same staged reload, which says what it swapped
    project = warned_log(tmp_path, method)
    with fc.in_project(project):
        result = sync_method(
            DltPipelineRunner(project),
            method,
            scenarios.NAME,
            source_of(*resources),
            full_refresh=True,
        )

    assert result["status"] == "success", result.get("error")
    assert result["_refreshed"] == {"dataset": scenarios.SCHEMA, "tables": reloaded}


@pytest.mark.parametrize("method", sorted(SCENARIO))
@pytest.mark.parametrize(
    ("resources", "reloaded"), [(("events",), ["events"]), ((), ["events", "log"])]
)
def test_replace_only_full_refresh_names_the_tables_it_reloaded(
    tmp_path: Path, method: str, resources: tuple[str, ...], reloaded: list[str]
) -> None:
    project = warned_log(tmp_path, method)
    with fc.in_project(project), not_staged():
        result = sync_method(
            DltPipelineRunner(project),
            method,
            scenarios.NAME,
            source_of(*resources, replace=("events", "log")),
            full_refresh=True,
        )

    assert result["status"] == "success", result.get("error")
    assert result["_refreshed"] == {"dataset": scenarios.SCHEMA, "tables": reloaded}


@pytest.mark.parametrize("method", sorted(SCENARIO))
def test_a_plain_sync_names_no_tables(tmp_path: Path, method: str) -> None:
    project = warned_log(tmp_path, method)
    with fc.in_project(project):
        result = sync_method(
            DltPipelineRunner(project),
            method,
            scenarios.NAME,
            source_of(replace=("events", "log")),
        )

    assert result["status"] == "success", result.get("error")
    assert "_refreshed" not in result


def write_record(project: Path, content: dict[str, Any]) -> None:
    path = project / RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content), encoding="utf-8")


def success(dataset: str, tables: list[str]) -> dict[str, Any]:
    return {"status": "success", "_refreshed": {"dataset": dataset, "tables": tables}}


def test_refreshed_tables_leave_and_the_rest_stays(tmp_path: Path) -> None:
    from dango.ingestion.possible_duplicates import apply_to_result

    tables = {"log": ["1"], "log__tags": ["1"], "other": ["1"]}
    write_record(
        tmp_path, {"dataset": "raw_ev", "tables": tables, "parents": {"log__tags": ["log"]}}
    )
    result = success("raw_ev", ["log", "log__tags", "events"])

    text = apply_to_result(tmp_path, scenarios.NAME, result, full_refresh=True)

    saved = record(tmp_path)
    assert saved is not None and saved["tables"] == {"other": ["1"]}
    assert result["possible_duplicates"] == ["raw_ev.other"]
    assert text is not None and '"raw_ev"."other"' in text
    assert "_refreshed" not in result  # used here, never stored or shown


def test_refresh_into_another_dataset_clears_nothing(tmp_path: Path) -> None:
    from dango.ingestion.possible_duplicates import apply_to_result

    write_record(tmp_path, {"dataset": "raw_ev", "tables": {"log": ["1"]}})

    apply_to_result(tmp_path, scenarios.NAME, success("raw_other", ["log"]), full_refresh=True)

    saved = record(tmp_path)
    assert saved is not None and saved["tables"] == {"log": ["1"]}


@pytest.mark.parametrize("result", [{"status": "success"}, success("raw_ev", [])])
def test_refresh_that_reloaded_no_warned_table_clears_nothing(
    tmp_path: Path, result: dict[str, Any]
) -> None:
    from dango.ingestion.possible_duplicates import apply_to_result

    write_record(tmp_path, {"dataset": "raw_ev", "tables": {"log": ["1"]}})

    apply_to_result(tmp_path, scenarios.NAME, result, full_refresh=True)

    saved = record(tmp_path)
    assert saved is not None and saved["tables"] == {"log": ["1"]}


@pytest.mark.parametrize(("status", "full_refresh"), [("failed", True), ("success", False)])
def test_only_a_successful_full_refresh_clears_tables(
    tmp_path: Path, status: str, full_refresh: bool
) -> None:
    from dango.ingestion.possible_duplicates import apply_to_result

    write_record(tmp_path, {"dataset": "raw_ev", "tables": {"log": ["1"]}})
    result = {**success("raw_ev", ["log"]), "status": status}

    apply_to_result(tmp_path, scenarios.NAME, result, full_refresh=full_refresh)

    saved = record(tmp_path)
    assert saved is not None and saved["tables"] == {"log": ["1"]}
    assert "_refreshed" not in result


def test_unreadable_warning_stays_after_a_full_refresh(tmp_path: Path) -> None:
    from dango.ingestion.possible_duplicates import apply_to_result

    (tmp_path / RECORD).parent.mkdir(parents=True)
    (tmp_path / RECORD).write_text("not json", encoding="utf-8")

    result = success("raw_ev", ["log", "events"])
    text = apply_to_result(tmp_path, scenarios.NAME, result, full_refresh=True)

    assert (tmp_path / RECORD).exists()
    assert result["possible_duplicates"] == []
    # The tables are not known, so the message does not promise that a full refresh clears them
    assert text is not None and "--full-refresh" not in text
