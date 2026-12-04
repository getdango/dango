"""tests/unit/test_full_refresh_shared_dataset_files.py

A `dlt_native` source can name the dataset of a file source (`raw_<name>`). A full refresh of
either one is refused when it would remove the other's table, and `dango validate` warns about
sources that share a dataset. Real dlt + DuckDB.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dango.cli.validate import ProjectValidator
from dango.config.models import DataSource
from dango.ingestion.shared_dataset import shared_dataset_warnings
from tests.factories.custom_dataset_projects import ids_in, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import entry_of, error_of, last_history, source_of
from tests.factories.shared_dataset_runs import (
    FILE_KINDS,
    file_entry_of,
    file_source,
    move_other,
    move_own,
    refused,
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
        assert error_of(summary, "f") == refused("raw_f", move_other("f", "a"), "f", "f", "a")
        entry = last_history(root, "f")
        assert entry["status"] == "failed" and entry["full_refresh"] is True

    def test_an_unreadable_sources_yml_stops_it(self, tmp_path: Path, kind: str) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [file_source(kind, "f")], {}))
        (root / ".dango" / "sources.yml").write_text("sources: [", encoding="utf-8")

        summary = sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True)

        assert ".dango/sources.yml could not be read" in error_of(summary, "f")
        assert ids_in(root, "raw_f", "f") == FILES

    def test_its_own_table_is_refused_too_beside_other_table_names(
        self, tmp_path: Path, kind: str
    ) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [native()], {"a": {"events": THEIRS}}))
        ok(sync_tables(root, [file_source(kind, "f")], {}))
        write_ids(root, "f", [200])

        summary = sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True)

        assert ids_in(root, "raw_f", "f") == FILES
        assert ids_in(root, "raw_f", "events") == THEIRS
        assert error_of(summary, "f") == refused("raw_f", move_other("f", "a"), "f", "f", "a")

    def test_a_first_full_refresh_whose_table_is_not_there_yet_runs(
        self, tmp_path: Path, kind: str
    ) -> None:
        root = set_up(tmp_path, kind)
        ok(sync_tables(root, [native()], {"a": {"events": THEIRS}}))

        ok(sync_tables(root, [file_source(kind, "f")], {}, full_refresh=True))

        assert ids_in(root, "raw_f", "f") == FILES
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

    expected = refused("raw_sales", move_own("a", "sales"), table, "a", "sales")
    assert error_of(summary, "a") == expected
    assert ids_in(root, "raw_sales", "sales") == FILES


def test_a_file_refresh_finds_a_table_stored_in_another_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCHEMA__NAMING", "direct")
    root = set_up(tmp_path, "local_files", "sales")
    ok(sync_tables(root, [source_of(NATIVE, "a", "raw_sales")], {"a": {"Sales": THEIRS}}))

    summary = sync_tables(root, [file_source("local_files", "sales")], {}, full_refresh=True)

    expected = refused("raw_sales", move_other("sales", "a"), "sales", "sales", "a")
    assert error_of(summary, "sales") == expected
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


def warning(first: str, second: str, moved: str, dataset: str = "shared") -> str:
    other = first if moved == second else second
    return (
        f"Sources '{first}' and '{second}' share the dataset {dataset}. A plain sync of one can "
        "change the other's rows, and `dango sync --full-refresh` of either is refused once the "
        f"tables it would replace exist there. Give '{moved}' a dataset_name of its own, run "
        f"`dango sync {moved} --full-refresh` so its history is loaded there, and check its rows "
        f"there before any full refresh of '{other}'."
    )


class TestValidate:
    def test_it_warns_about_two_sources_of_one_dataset(self, tmp_path: Path) -> None:
        # Whatever their tables are, and before anything is loaded
        root = project(
            tmp_path, "p", entry_of(NATIVE, "a", "shared"), entry_of(NATIVE, "b", "shared")
        )

        assert shared_warnings(root) == [warning("a", "b", "a")]

    def test_it_does_not_warn_about_separate_datasets(self, tmp_path: Path) -> None:
        root = project(tmp_path, "p", entry_of(NATIVE, "a"), entry_of(NATIVE, "b"))

        assert shared_warnings(root) == []

    @pytest.mark.parametrize("name", ["f", "0f"])
    def test_it_names_the_source_that_can_change_its_dataset(
        self, tmp_path: Path, name: str
    ) -> None:
        # `0f` sorts before `a`, `f` after it
        root = project(
            tmp_path,
            "p",
            file_entry_of("local_files", name),
            entry_of(NATIVE, "a", f"raw_{name}"),
        )

        first, second = sorted(["a", name])
        assert shared_warnings(root) == [warning(first, second, "a", f"raw_{name}")]

    def test_when_neither_source_can_change_its_dataset(self) -> None:
        # dlt writes `raw_x__y` and `raw_x_y` as one dataset
        sources = [source_of("registry", "x__y"), source_of("registry", "x_y")]

        [(name, message)] = shared_dataset_warnings(sources)

        assert name == "x__y"
        assert message.endswith(
            "Only a dlt_native source can set a dataset_name: give these sources names that lead "
            "to different datasets, and check their rows there before any further full refresh."
        )
