"""tests/unit/test_full_refresh_never_drops_claimed.py

A staged `--full-refresh` of source `<x>` creates and drops `raw_<x>_fullrefresh_staging` and its
`_staging`. When another source loads into one of those schemas, or `sources.yml` cannot be read, the
refresh is refused and nothing is dropped or written. Real dlt + DuckDB, both sync methods.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dango.cli.validate import ProjectValidator
from dango.config.models import DataSource
from tests.factories.custom_dataset_projects import ids_in, plant, tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, pipeline_dirs, project
from tests.factories.full_refresh_runs import (
    METHODS,
    entry_of,
    error_of,
    last_history,
    source_of,
    sync_all,
)
from tests.factories.run_sync_runs import file_entry

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("machine_wide_dlt_state")]

STAGING = "raw_a_fullrefresh_staging"
INTERNAL = "raw_a_fullrefresh_staging_staging"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def refreshed(root: Path, *sources: DataSource, **rows: int) -> dict[str, Any]:
    return sync_all(root, list(sources), rows=rows, full_refresh=True)


def synced(root: Path, *sources: DataSource, **rows: int) -> None:
    summary = sync_all(root, list(sources), rows=rows)
    assert summary["failed_count"] == 0, summary["failed_sources"]


def refusal_of(claimed: str, claimant: str) -> str:
    return (
        f"Source 'a' was not fully refreshed: a full refresh stages its reload in {claimed}, the "
        f"schema of source '{claimant}', and drops that schema. Nothing was changed. Rename one of "
        "the two sources, or set another dataset_name on one of them. A sync without "
        "--full-refresh is not affected."
    )


@pytest.mark.parametrize("method", METHODS)
class TestAClaimedStagingSchemaIsNeverDropped:
    @pytest.mark.parametrize(
        ("claimant", "claimed"),
        [("a_fullrefresh_staging", STAGING), ("a_fullrefresh_staging_staging", INTERNAL)],
        ids=["staging", "staging_staging"],
    )
    def test_the_refresh_is_refused_and_the_claimants_rows_survive(
        self, tmp_path: Path, method: str, claimant: str, claimed: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, claimant))
        synced(root, source_of(method, "a"), source_of(method, claimant))
        before = tables_by_schema(root)

        summary = refreshed(root, source_of(method, "a"), a=8)

        assert summary["success_count"] == 0 and summary["failed_count"] == 1
        assert error_of(summary, "a") == refusal_of(claimed, claimant)
        assert ids_in(root, claimed) == upto(5)
        assert ids_in(root, "raw_a") == upto(5)  # not refreshed
        assert tables_by_schema(root) == before  # nothing dropped or created
        assert claimant in pipeline_dirs()  # the claimant's cursor is kept
        entry = last_history(root, "a")
        assert entry["status"] == "failed" and entry["full_refresh"] is True
        assert " ".join(entry["error_message"].split()) == refusal_of(claimed, claimant)

    def test_a_disabled_claimant_still_blocks_it(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, STAGING[4:]))
        synced(root, source_of(method, "a"), source_of(method, STAGING[4:]))
        project(tmp_path, "p", entry_of(method, "a"), entry_of(method, STAGING[4:], enabled=False))

        summary = refreshed(root, source_of(method, "a"), a=8)

        assert error_of(summary, "a") == refusal_of(STAGING, STAGING[4:])
        assert ids_in(root, STAGING) == upto(5)

    def test_a_claimant_whose_dataset_dlt_rewrites_blocks_it(
        self, tmp_path: Path, method: str
    ) -> None:
        claimant = source_of("dlt_native", "b", "Raw-A-Fullrefresh-Staging")
        root = project(
            tmp_path,
            "p",
            entry_of(method, "a"),
            entry_of("dlt_native", "b", "Raw-A-Fullrefresh-Staging"),
        )
        synced(root, source_of(method, "a"), claimant)

        summary = refreshed(root, source_of(method, "a"), a=8)

        assert error_of(summary, "a") == refusal_of(STAGING, "b")
        assert ids_in(root, STAGING) == upto(5)

    def test_a_claimant_given_to_the_sync_but_missing_from_sources_yml_blocks_it(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))

        summary = sync_all(
            root, [source_of(method, "a"), source_of(method, STAGING[4:])], full_refresh=True
        )

        assert error_of(summary, "a") == refusal_of(STAGING, STAGING[4:])
        assert summary["success_sources"] == [STAGING[4:]]  # the claimant itself syncs
        assert ids_in(root, STAGING) == upto(5)

    def test_a_file_source_claimant_keeps_its_table(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), file_entry(STAGING[4:]))
        plant(root, STAGING, ("uploads",))

        summary = refreshed(root, source_of(method, "a"))

        assert error_of(summary, "a") == refusal_of(STAGING, STAGING[4:])
        assert tables_by_schema(root) == {STAGING: ["uploads"]}

    def test_an_unreadable_sources_yml_never_leads_to_a_drop(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"))
        plant(root, STAGING, ("kept",))
        (root / ".dango" / "sources.yml").write_text("sources: [: broken", encoding="utf-8")

        summary = refreshed(root, source_of(method, "a"))

        message = error_of(summary, "a")
        assert "was not fully refreshed" in message and "sources.yml" in message
        assert tables_by_schema(root) == {STAGING: ["kept"]}

    def test_the_other_sources_of_the_run_are_refreshed(self, tmp_path: Path, method: str) -> None:
        names = ["a", STAGING[4:], "c"]
        root = project(tmp_path, "p", *(entry_of(method, name) for name in names))
        sources = [source_of(method, name) for name in names]
        synced(root, *sources)

        summary = refreshed(root, source_of(method, "a"), source_of(method, "c"), c=8)

        assert summary["success_sources"] == ["c"]
        assert ids_in(root, "raw_c") == upto(8)
        assert ids_in(root, STAGING) == upto(5)

    def test_a_plain_sync_of_the_source_is_not_refused(self, tmp_path: Path, method: str) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, STAGING[4:]))
        synced(root, source_of(method, "a"), source_of(method, STAGING[4:]))

        synced(root, source_of(method, "a"), a=8)

        assert ids_in(root, "raw_a") == upto(8)
        assert ids_in(root, STAGING) == upto(5)

    def test_a_replace_source_does_not_stage_and_is_not_refused(
        self, tmp_path: Path, method: str
    ) -> None:
        root = project(tmp_path, "p", entry_of(method, "a"), entry_of(method, STAGING[4:]))
        synced(root, source_of(method, STAGING[4:]))
        sync_all(root, [source_of(method, "a")], disposition="replace")

        summary = sync_all(
            root,
            [source_of(method, "a")],
            rows={"a": 8},
            full_refresh=True,
            disposition="replace",
        )

        assert summary["failed_count"] == 0, summary["failed_sources"]
        assert ids_in(root, "raw_a") == upto(8)
        assert ids_in(root, STAGING) == upto(5)


def test_the_written_name_of_a_rewritten_dataset_is_the_one_checked(tmp_path: Path) -> None:
    owner = source_of("dlt_native", "a", "Raw-Dash")
    claimant = source_of("dlt_native", "b", "raw_dash_fullrefresh_staging")
    root = project(
        tmp_path,
        "p",
        entry_of("dlt_native", "a", "Raw-Dash"),
        entry_of("dlt_native", "b", "raw_dash_fullrefresh_staging"),
    )
    synced(root, owner, claimant)

    summary = refreshed(root, owner, a=8)

    assert error_of(summary, "a") == refusal_of("raw_dash_fullrefresh_staging", "b")
    assert ids_in(root, "raw_dash_fullrefresh_staging") == upto(5)
    assert ids_in(root, "raw_dash") == upto(5)


def test_dango_validate_warns_about_the_pair(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        "p",
        entry_of("dlt_native", "a"),
        file_entry("a_fullrefresh_staging", enabled=False),
        entry_of("dlt_native", "c"),
    )
    validator = ProjectValidator(root)

    validator._check_dataset_collisions()

    rows = [r for r in validator.results if r.name.startswith("Dataset")]
    assert [(r.name, r.status) for r in rows] == [("Dataset: a_fullrefresh_staging", "warn")]
    message = " ".join(rows[0].message.split())
    assert "raw_a_fullrefresh_staging" in message
    assert "`dango sync a --full-refresh` is refused" in message


def test_dango_validate_says_nothing_for_a_file_source_with_that_neighbour(
    tmp_path: Path,
) -> None:
    root = project(tmp_path, "p", file_entry("a"), file_entry("a_fullrefresh_staging"))
    validator = ProjectValidator(root)

    validator._check_dataset_collisions()

    assert [r for r in validator.results if r.name.startswith("Dataset")] == []
