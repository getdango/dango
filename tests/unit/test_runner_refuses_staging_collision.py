"""tests/unit/test_runner_refuses_staging_collision.py

A source `<x>` whose dlt staging schema (`raw_<x>_staging`) is the schema of another configured
source is not synced: dlt writes its merge-staging tables there and empties the same-named tables
of the other source after every sync. The refusal is a failed result naming both sources and the
fix; nothing is written for `<x>` and the other sources of the run still sync. Real dlt + DuckDB,
both sync methods.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dango.cli.validate import ProjectValidator
from tests.factories.custom_dataset_projects import tables_by_schema
from tests.factories.dlt_state_projects import ids, isolate_home, project
from tests.factories.run_sync_runs import (
    file_entry,
    native_entry,
    native_source,
    registry_entry,
    registry_source,
    run,
)

pytestmark = pytest.mark.unit

OWNERS = [
    pytest.param(native_entry, native_source, id="dlt_native"),
    pytest.param(
        lambda name, *a, **k: registry_entry(name, **k),
        lambda name, *a, **k: registry_source(name, **k),
        id="registry",
    ),
]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def upto(n: int) -> list[int]:
    return list(range(1, n + 1))


def refusal(summary: dict[str, Any], name: str) -> str:
    failed = [f for f in summary["failed_sources"] if f["name"] == name]
    assert len(failed) == 1, summary["failed_sources"]
    return " ".join(str(failed[0]["error"]).split())


@pytest.mark.parametrize(("entry", "source"), OWNERS)
class TestTheOwnerOfTheStagingSchemaIsRefused:
    def test_a_file_source_claiming_the_staging_schema_blocks_the_sync(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"), file_entry("a_staging"))

        summary, called = run(root, [source("a")])

        assert called == []
        assert summary["success_count"] == 0 and summary["failed_count"] == 1
        assert refusal(summary, "a") == (
            "Source 'a' was not synced: dlt writes its merge-staging tables into raw_a_staging, "
            "the schema of source 'a_staging', and empties same-named tables there. "
            "Rename one of the two sources, or set another dataset_name on one of them."
        )
        assert tables_by_schema(root) == {}  # nothing was written for `a`

    def test_a_disabled_claimant_still_blocks_it(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"), file_entry("a_staging", enabled=False))

        summary, called = run(root, [source("a")])

        assert called == [] and summary["failed_count"] == 1
        assert "'a_staging'" in refusal(summary, "a")

    def test_a_claimant_whose_dataset_dlt_rewrites_blocks_it(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"), native_entry("b", "Raw-A-Staging"))

        summary, called = run(root, [source("a")])

        assert called == [] and summary["failed_count"] == 1
        message = refusal(summary, "a")
        assert "raw_a_staging" in message and "source 'b'" in message

    def test_other_sources_of_the_same_run_still_sync(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"), file_entry("a_staging"), entry("c"))

        summary, called = run(root, [source("a"), source("c")])

        assert called == ["c"]
        assert summary["success_sources"] == ["c"]
        assert [f["name"] for f in summary["failed_sources"]] == ["a"]
        assert ids(root, "c") == upto(5)
        assert "raw_a" not in tables_by_schema(root)


@pytest.mark.parametrize(("entry", "source"), OWNERS)
class TestNothingElseIsRefused:
    def test_the_claimant_itself_is_synced_and_keeps_its_data(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"), entry("a_staging"))

        summary, called = run(root, [source("a"), source("a_staging")])

        assert called == ["a_staging"]
        assert summary["success_sources"] == ["a_staging"]
        assert [f["name"] for f in summary["failed_sources"]] == ["a"]
        assert ids(root, "a_staging") == upto(5)

    def test_the_claimant_synced_on_its_own_is_not_refused(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"), entry("a_staging"))

        summary, called = run(root, [source("a_staging")])

        assert called == ["a_staging"]
        assert summary["failed_count"] == 0
        assert ids(root, "a_staging") == upto(5)

    def test_sources_with_no_collision_sync_as_before(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"), entry("b"), entry("a_other"))

        summary, called = run(root, [source("a"), source("b"), source("a_other")])

        assert called == ["a", "b", "a_other"]
        assert summary["failed_count"] == 0 and summary["success_count"] == 3

    def test_a_source_given_to_the_sync_but_missing_from_sources_yml_still_collides(
        self, tmp_path: Path, entry: Any, source: Any
    ) -> None:
        root = project(tmp_path, "p", entry("a"))

        summary, called = run(root, [source("a"), source("a_staging")])

        assert called == ["a_staging"]
        assert [f["name"] for f in summary["failed_sources"]] == ["a"]


def test_dango_validate_says_the_sync_is_refused(tmp_path: Path) -> None:
    root = project(tmp_path, "p", native_entry("a"), file_entry("a_staging"))
    validator = ProjectValidator(root)

    validator._check_dataset_collisions()

    rows = [r for r in validator.results if r.name.startswith("Dataset")]
    assert len(rows) == 1 and rows[0].status == "warn"
    message = " ".join(rows[0].message.split())
    assert "empties" in message and "refuses to sync 'a'" in message
