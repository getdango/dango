"""tests/unit/test_recovery_messages.py

Advice after a failed sync must not lead to lost rows, and `source remove` must name what stays.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.config.models import DataSource
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.sources.setup_lifecycle import remove_source
from tests.factories.custom_dataset_projects import tables_by_schema, warehouse
from tests.factories.dlt_state_projects import entry, isolate_home, write_sources
from tests.factories.ownership_runs import cleaned, load, sql

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


# --- advice after a failed sync ------------------------------------------------------------------


def guidance(message: str) -> str:
    runner = object.__new__(DltPipelineRunner)
    return str(runner._analyze_error(Exception(message), "my_source"))


def test_schema_error_advice_says_what_a_full_refresh_loses() -> None:
    text = guidance("unexpected column type in payload")
    flat = " ".join(text.split())
    assert "Data Validation Error" in text
    assert "1. Run full refresh" not in text
    # the plain re-run comes first, the destructive command only after it, with its cost
    assert flat.index("dango sync my_source ") < flat.index("--full-refresh")
    assert "last resort" in flat
    assert "Rows the source can no longer return are lost" in flat
    assert "--since" in flat and "--backfill" in flat
    assert "dango stop" in flat and "data/warehouse.duckdb" in flat


def test_generic_error_advice_does_not_suggest_a_full_refresh() -> None:
    text = guidance("something odd happened")
    assert "Sync Error for 'my_source'" in text
    assert "full refresh" not in text.lower()
    assert "full-refresh" not in text
    assert "4. Check API documentation" in text


@pytest.mark.parametrize(
    "message",
    [
        "401 unauthorized",
        "429 too many requests",
        "column mismatch",
        "could not set lock on file",
        "connection refused",
        "something odd happened",
    ],
)
def test_no_error_category_names_full_refresh_without_its_cost(message: str) -> None:
    flat = " ".join(guidance(message).split())
    assert "full-refresh" not in flat or "are lost" in flat


# --- what `source remove` says it left behind ----------------------------------------------------


@pytest.fixture
def _no_docs() -> Iterator[None]:
    target = "dango.transformation.docs_locked.generate_dbt_docs_locked"
    with patch(target, lambda *_a, **_k: (True, "")):
        yield


def removed(root: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    from dango.cli.main import cli

    monkeypatch.chdir(root)
    monkeypatch.setenv("COLUMNS", "400")
    result = CliRunner().invoke(cli, ["source", "remove", name, "--yes"])
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def loaded(root: Path, name: str, dataset: str | None = None) -> None:
    native = {"dataset_name": dataset} if dataset else {}
    write_sources(root, entry(name, **native))
    load(root, name, dataset=dataset)


def csv_load_then_keep(root: Path, name: str) -> None:
    """A configured csv source with one file, loaded by the real file loader."""
    folder = root / "data" / f"{name}_files"
    folder.mkdir(parents=True)
    (folder / "a.csv").write_text("id,n\n1,x\n2,y\n", encoding="utf-8")
    config = {"directory": str(folder), "file_pattern": "*.csv"}
    write_sources(root, {"name": name, "type": "csv", "csv": config})
    source = DataSource(name=name, type="csv", csv=config)
    result = DltPipelineRunner(root)._run_csv_source(source)
    assert result["status"] == "success", result


def sentence_with(text: str, needle: str) -> str:
    """The `Warehouse:` note that names `needle`."""
    notes = [part for part in text.split("Warehouse: ")[1:] if needle in part]
    assert notes, f"no note names {needle}: {text}"
    return notes[0]


@pytest.mark.usefixtures("_no_docs")
def test_remove_names_the_real_tables_and_what_db_clean_does_with_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    loaded(root, "shop")
    sql(
        root,
        "CREATE SCHEMA staging",
        "CREATE TABLE staging.stg_shop__events AS SELECT 1 AS id",
    )

    out = removed(root, monkeypatch, "shop")

    assert "raw.shop" not in out and "staging.shop" not in out
    assert "db query" not in out
    assert "(including this one)" not in out
    can = sentence_with(out, "raw_shop.events")
    assert can.startswith("`dango db clean` can remove")
    stays = sentence_with(out, "staging.stg_shop__events")
    assert "`dango db clean` does not remove" in stays
    assert "raw_shop" not in stays

    cleaned(root, monkeypatch)  # the claims hold
    left = tables_by_schema(root)
    assert "raw_shop" not in left
    assert left["staging"] == ["stg_shop__events"]


@pytest.mark.usefixtures("_no_docs")
def test_remove_of_a_custom_dataset_does_not_promise_db_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    loaded(root, "shop", dataset="analytics")

    out = removed(root, monkeypatch, "shop")

    assert "raw.shop" not in out and "raw_shop" not in out
    stays = sentence_with(out, "analytics.events")
    assert "`dango db clean` does not remove" in stays
    assert "can remove" not in out

    cleaned(root, monkeypatch)
    assert "events" in tables_by_schema(root)["analytics"]


@pytest.mark.usefixtures("_no_docs")
def test_remove_from_a_shared_dataset_warns_about_the_other_sources_full_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    loaded(root, "shop", dataset="raw_both")
    write_sources(
        root, entry("shop", dataset_name="raw_both"), entry("crm", dataset_name="raw_both")
    )

    out = removed(root, monkeypatch, "shop")

    note = sentence_with(out, "raw_both.events")
    assert "source 'crm' also loads into" in note
    assert "dango sync crm --full-refresh" in note and "drop or empty" in note
    assert "can remove" not in out
    cleaned(root, monkeypatch)
    assert "events" in tables_by_schema(root)["raw_both"]


@pytest.mark.usefixtures("_no_docs")
@pytest.mark.parametrize("make_empty_warehouse", [False, True])
def test_remove_of_a_never_synced_source_claims_no_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_empty_warehouse: bool
) -> None:
    root = tmp_path / "p"
    write_sources(root, entry("shop"))
    if make_empty_warehouse:
        sql(root, "CREATE SCHEMA raw_other", "CREATE TABLE raw_other.events AS SELECT 1 AS id")

    out = removed(root, monkeypatch, "shop")

    assert "Data still exists" not in out
    assert "raw_other" not in out
    assert "nothing for `dango db clean` to remove" in out


@pytest.mark.usefixtures("_no_docs")
def test_remove_with_only_dlt_tables_left_does_not_say_there_is_nothing_to_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    loaded(root, "shop")
    sql(root, "DROP TABLE raw_shop.events", "DROP TABLE raw_shop.events__kids")

    out = removed(root, monkeypatch, "shop")

    assert "nothing for" not in out
    assert "no data tables of 'shop' were found" in out
    assert "bookkeeping tables left in raw_shop" in out
    cleaned(root, monkeypatch)
    assert "raw_shop" not in tables_by_schema(root)


@pytest.mark.usefixtures("_no_docs")
def test_remove_of_a_file_source_names_its_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    csv_load_then_keep(root, "files")

    out = removed(root, monkeypatch, "files")

    can = sentence_with(out, "raw_files.files")
    assert can.startswith("`dango db clean` can remove")
    cleaned(root, monkeypatch)
    assert "raw_files" not in tables_by_schema(root)


@pytest.mark.usefixtures("_no_docs")
def test_remove_with_an_unreadable_warehouse_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "p"
    write_sources(root, entry("shop"))
    warehouse(root).parent.mkdir(parents=True)
    warehouse(root).write_bytes(b"not a duckdb file" * 64)

    out = removed(root, monkeypatch, "shop")

    assert "could not be read" in out
    assert "raw_shop" in out
    assert "nothing for" not in out and "can remove these" not in out


def test_service_result_carries_the_notes_without_changing_the_warehouse(tmp_path: Path) -> None:
    """The MCP `remove_source` tool returns these warnings; a dry run reports the same."""
    root = tmp_path / "p"
    loaded(root, "shop")
    other: Any = {"name": "crm", "type": "dlt_native", "dlt_native": entry("crm")["dlt_native"]}
    write_sources(root, entry("shop"), other)
    before = tables_by_schema(root)

    dry = remove_source(root, "shop", dry_run=True)
    real = remove_source(root, "shop")

    for result in (dry, real):
        notes = [w for w in result.warnings if w.startswith("Warehouse: ")]
        assert any("raw_shop.events" in note for note in notes), result.warnings
        assert all(note.isascii() for note in notes)
    assert tables_by_schema(root) == before
