"""tests/unit/test_recovery_messages.py

Advice after a failed sync must not lead to lost rows, and `source remove` must name what stays.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.cli import source_wizard
from dango.cli.commands import mcp_operations
from dango.config.models import DataSource
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.sources.registry import SOURCE_REGISTRY
from dango.ingestion.sources.setup_lifecycle import remove_source
from tests.factories.custom_dataset_projects import tables_by_schema, warehouse
from tests.factories.dlt_state_projects import entry, isolate_home, pipelines_dir, write_sources
from tests.factories.ownership_runs import cleaned, load, sql
from tests.unit.test_sync_full_refresh_prompt import _invoke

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
    assert "data/warehouse.duckdb.wal, if it is there" in flat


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


# --- other places that offer a full refresh --------------------------------------------------------

COST = "Rows the source can no longer return are lost."


def test_cli_full_refresh_confirm_says_what_is_lost() -> None:
    result, _run_sync = _invoke(["--full-refresh"], input_text="yes\nno\n", interactive=True)
    plain = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).split())
    assert COST in plain, plain


def test_mcp_full_refresh_warning_and_docstring_say_what_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_sources(tmp_path, entry("shop"))
    monkeypatch.setattr(mcp_operations, "_get_project_root", lambda: tmp_path)
    result = mcp_operations.run_sync("shop", full_refresh=True, dry_run=True)
    assert COST in result["warnings"], result
    assert COST in " ".join(str(mcp_operations.run_sync.__doc__).split())


def test_wizard_full_refresh_hints_say_what_is_lost() -> None:
    hint = [line for line in SOURCE_REGISTRY["google_analytics"]["setup_guide"] if "full" in line]
    assert hint and all(COST in line for line in hint), hint
    wizard = Path(source_wizard.__file__).read_text(encoding="utf-8").splitlines()
    offers = [n for n, line in enumerate(wizard) if "dango sync --full-refresh" in line]
    assert len(offers) == 2
    assert all(COST in wizard[n + 1] for n in offers)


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
    assert "--full-refresh" not in stays  # only dbt tables stay: no sync position at stake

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
    assert "add 'shop' again, run `dango sync shop --full-refresh` as its first sync" in stays, (
        stays
    )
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
    assert "dango sync crm --full-refresh" in note
    assert "are refused for the tables 'shop' loaded rows into" in note
    assert "any other table there can still be dropped or emptied" in note
    assert (pipelines_dir(root) / "shop" / "state.json").exists()  # the saved state the note names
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
    longer: Any = {**other, "name": "shop__eu"}
    write_sources(root, entry("shop"), other, longer)
    sql(
        root,
        "CREATE SCHEMA staging",
        "CREATE TABLE staging.stg_shop__events AS SELECT 1 AS id",
        "CREATE TABLE staging.stg_shop__eu__events AS SELECT 1 AS id",
    )
    before = tables_by_schema(root)

    dry = remove_source(root, "shop", dry_run=True)
    real = remove_source(root, "shop")

    for result in (dry, real):
        notes = [w for w in result.warnings if w.startswith("Warehouse: ")]
        can = [note for note in notes if "raw_shop.events" in note]
        assert can and can[0].startswith("Warehouse: `dango db clean` can remove"), notes
        assert any("staging.stg_shop__events" in note for note in notes), notes
        assert not any("stg_shop__eu__events" in note for note in notes), notes
        assert all(note.isascii() for note in notes)
    assert tables_by_schema(root) == before
