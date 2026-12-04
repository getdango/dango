"""tests/unit/test_full_refresh_shared_dataset_files.py

A `dlt_native` source can name the dataset of a file source (`raw_<name>`). A full refresh of
either one is refused when it would remove the other's table, and `dango validate` warns about
sources that share a dataset. Real dlt + DuckDB.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dango.cli.validate import ProjectValidator
from dango.config.models import DataSource
from tests.factories.custom_dataset_projects import ids_in, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, pipelines_dir, project
from tests.factories.full_refresh_runs import entry_of, error_of, last_history, source_of
from tests.factories.shared_dataset_runs import (
    FILE_KINDS,
    file_entry_of,
    file_source,
    sync_tables,
    write_ids,
)

pytestmark = pytest.mark.unit

NATIVE = "dlt_native"
FILES = [100, 101]
THEIRS = [1, 2, 3, 4]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def ok(summary: dict[str, Any]) -> None:
    assert summary["failed_count"] == 0, summary["failed_sources"]


def native() -> DataSource:
    return source_of(NATIVE, "a", "raw_f")


def set_up(tmp_path: Path, kind: str, name: str = "f") -> Path:
    root = project(tmp_path, "p", file_entry_of(kind, name), entry_of(NATIVE, "a", f"raw_{name}"))
    write_ids(root, name, FILES)
    return root


@pytest.mark.parametrize("kind", FILE_KINDS)
class TestAFileSourceSharingADataset:
    def test_its_full_refresh_does_not_drop_the_other_sources_table(
        self, tmp_path: Path, kind: str
    ) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [native()], {"a": {"f": THEIRS}}))

        summary = sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True)

        assert ids_in(root, "raw_f", "f") == THEIRS
        assert tables_by_schema(root)["raw_f"].count("f") == 1
        message = (
            "Source 'f' was not fully refreshed: it shares the dataset raw_f with source 'a', "
            "which also writes the table(s) f. A full refresh drops or empties those tables "
            "before reloading them with the rows of 'f' only. No data was dropped or loaded. "
            "Give each source its own dataset (dataset_name on a dlt_native source), then run "
            "the refresh again."
        )
        assert error_of(summary, "f") == message
        entry = last_history(root, "f")
        assert entry["status"] == "failed" and entry["full_refresh"] is True

    def test_a_sharer_with_no_local_record_blocks_it(self, tmp_path: Path, kind: str) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [native()], {"a": {"events": THEIRS}}))
        shutil.rmtree(pipelines_dir() / "a")

        summary = sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True)

        assert "no record of the tables 'a' writes" in error_of(summary, "f")
        assert "f" not in tables_by_schema(root)["raw_f"]

    def test_an_unreadable_sources_yml_stops_it(self, tmp_path: Path, kind: str) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [file_source(kind, "f")], {}))
        (root / ".dango" / "sources.yml").write_text("sources: [", encoding="utf-8")

        summary = sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True)

        assert ".dango/sources.yml could not be read" in error_of(summary, "f")
        assert ids_in(root, "raw_f", "f") == FILES

    def test_different_table_names_are_refreshed_and_the_other_rows_survive(
        self, tmp_path: Path, kind: str
    ) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [native()], {"a": {"events": THEIRS}}))
        ok(sync_tables(root, [file_source(kind, "f")], {}))
        write_ids(root, "f", [200])

        ok(sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True))

        assert ids_in(root, "raw_f", "f") == [200]
        assert ids_in(root, "raw_f", "events") == THEIRS

    def test_a_plain_sync_is_not_refused(self, tmp_path: Path, kind: str) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [native()], {"a": {"events": THEIRS}}))

        ok(sync_tables(root, [file_source(kind, "f")], {}))

        assert ids_in(root, "raw_f", "f") == FILES


@pytest.mark.parametrize("table", ["sales", "Sales"])
def test_a_staged_refresh_does_not_replace_a_file_sources_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    # With dlt's `direct` naming a table keeps its case; DuckDB reads `Sales` and `sales` as one
    monkeypatch.setenv("SCHEMA__NAMING", "direct")
    root = set_up(tmp_path, "local_files", "sales")
    a = source_of(NATIVE, "a", "raw_sales")
    ok(sync_tables(root, [file_source("local_files", "sales")], {}))
    ok(sync_tables(root, [a], {"a": {"events": THEIRS}}))

    summary = sync_tables(root, [a], {"a": {table: THEIRS}}, full_refresh=True)

    assert f"source 'sales', which also writes the table(s) {table}." in error_of(summary, "a")
    assert ids_in(root, "raw_sales", "sales") == FILES


def test_a_file_refresh_finds_a_table_recorded_in_another_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEMA__NAMING", "direct")
    root = set_up(tmp_path, "local_files", "sales")
    ok(sync_tables(root, [source_of(NATIVE, "a", "raw_sales")], {"a": {"Sales": THEIRS}}))

    summary = sync_tables(root, [file_source("local_files", "sales")], {}, full_refresh=True)

    assert "which also writes the table(s) sales." in error_of(summary, "sales")
    assert ids_in(root, "raw_sales", "sales") == THEIRS


HEAVY = (
    "_check_scaffold",
    "_check_dbt_setup",
    "_check_model_sql_portability",
    "_check_script_paths",
    "_check_database",
    "_check_dependencies",
    "_check_permissions",
    "_check_tracked_secrets",
)


def shared_warnings(root: Path) -> list[str]:
    validator = ProjectValidator(root)
    with patch.multiple(validator, **{name: MagicMock() for name in HEAVY}):
        validator.validate_all(display=False, include_connectivity=False)
    return [
        " ".join(r.message.split())
        for r in validator.results
        if r.status == "warn" and "share the dataset" in r.message
    ]


class TestValidate:
    def pair(self, tmp_path: Path) -> tuple[Path, list[DataSource]]:
        root = project(
            tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "shared")
        )
        return root, [source_of(NATIVE, "a", "shared"), source_of(NATIVE, "b", "shared")]

    def test_it_warns_about_a_table_both_write(self, tmp_path: Path) -> None:
        root, sources = self.pair(tmp_path)
        ok(sync_tables(root, sources, {"a": {"events": [1]}, "b": {"events": [2]}}))

        assert shared_warnings(root) == [
            "Sources 'a' and 'b' share the dataset shared and both write the table(s) events, so "
            "`dango sync --full-refresh` of either can be refused, and a plain sync of one can "
            "change the other's rows. Give each source its own dataset (dataset_name on a "
            "dlt_native source)."
        ]

    def test_it_warns_when_a_sources_tables_are_unknown(self, tmp_path: Path) -> None:
        root, sources = self.pair(tmp_path)
        ok(sync_tables(root, sources[:1], {"a": {"events": [1]}}))

        assert shared_warnings(root) == [
            "Sources 'a' and 'b' share the dataset shared and Dango has no record of the tables "
            "'b' writes, so `dango sync a --full-refresh` can be refused. Give each source its "
            "own dataset (dataset_name on a dlt_native source)."
        ]

    def test_it_does_not_warn_about_different_table_names(self, tmp_path: Path) -> None:
        root, sources = self.pair(tmp_path)
        ok(sync_tables(root, sources, {"a": {"events": [1]}, "b": {"orders": [2]}}))

        assert shared_warnings(root) == []

    def test_it_does_not_warn_about_separate_datasets(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "a"), entry_of(NATIVE, "b"))

        assert shared_warnings(root) == []

    def test_it_warns_about_a_file_source_and_a_source_writing_its_table(
        self, tmp_path: Path
    ) -> None:
        root = set_up(tmp_path, "local_files")
        ok(sync_tables(root, [native()], {"a": {"f": [1]}}))

        warnings = shared_warnings(root)
        assert len(warnings) == 1
        assert "share the dataset raw_f and both write the table(s) f" in warnings[0]
