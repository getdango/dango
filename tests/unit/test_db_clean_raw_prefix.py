"""tests/unit/test_db_clean_raw_prefix.py

Only `raw` and schemas starting with the literal text `raw_` are orphan candidates (real DuckDB, real CLI).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dango.cli.commands import mcp_debug
from tests.factories.custom_dataset_projects import (
    db_status,
    orphan_schemas,
    plant,
    sources_of,
    tables_by_schema,
)
from tests.factories.dlt_state_projects import db_clean, isolate_home, project

pytestmark = pytest.mark.unit

# `_` is a wildcard in an unescaped LIKE: every one of these matches `raw_%` there.
USER_SCHEMAS = ["rawhistory", "raw2024", "rawhistory_staging", "raw-notes"]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def scratch(tmp_path: Path) -> Path:
    """A configured source `kept`, a leftover `raw_orphan`, a table in `raw`, the user's own schemas."""
    root = project(tmp_path, "p1", *sources_of(kept=None))
    for schema in ["raw_kept", "raw_orphan", *USER_SCHEMAS]:
        plant(root, schema)
    for schema in USER_SCHEMAS:  # proven, so the prefix rule alone is what leaves them alone
        plant(root, schema, [], proven=True)
    plant(root, "raw", ["loose_upload"])
    return root


def test_clean_drops_raw_and_raw_underscore_schemas_but_not_the_users_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = scratch(tmp_path)
    for schema in ["raw_orphan", "raw"]:
        plant(root, schema, [], proven=True)

    result = db_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert set(tables_by_schema(root)) == {"raw", "raw_kept", *USER_SCHEMAS}
    assert tables_by_schema(root)["raw"] == ["_dlt_version", "loose_upload"]
    assert "Dropped raw_orphan.t" in result.output
    assert "Kept raw.loose_upload: dlt's record in raw stays" in result.output
    for schema in USER_SCHEMAS:
        assert f"{schema}.t" not in result.output
    assert "Removed 2/2 orphaned table(s)" in result.output


def test_the_orphan_reports_list_only_raw_and_raw_underscore_schemas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = scratch(tmp_path)
    for schema in ["raw_orphan", "raw"]:
        plant(root, schema, [], proven=True)
    monkeypatch.setattr(mcp_debug, "_get_project_root", lambda: root)

    assert orphan_schemas(root) == {"raw_orphan"}  # `raw` has a dlt record: nothing goes
    report = mcp_debug.get_warehouse_health()
    assert {item["schema"] for item in report["orphaned_tables"]} == {"raw_orphan"}


def test_status_does_not_list_the_users_own_schemas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = scratch(tmp_path)
    for schema in ["raw_orphan", "raw"]:
        plant(root, schema, [], proven=True)

    result = db_status(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "raw_orphan" in result.output
    assert "raw_kept" in result.output
    assert "loose_upload" in result.output
    for schema in USER_SCHEMAS:
        assert schema not in result.output


def test_status_still_lists_a_configured_dataset_that_only_starts_with_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: a source's own dataset `rawdata` (and its staging schema) stays configured."""
    root = project(tmp_path, "p1", *sources_of(b="rawdata"))
    plant(root, "rawdata", ["events"])
    plant(root, "rawdata_staging", ["merge_copy"])

    result = db_status(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "Configured Tables" in result.output
    assert "events" in result.output
    assert "merge_copy" in result.output
    assert "Orphaned Tables" not in result.output


def test_the_prefix_stays_case_sensitive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: `RAW_x` and `Raw_y` were never candidates and still are not."""
    root = project(tmp_path, "p1", *sources_of(kept=None))
    for schema in ["RAW_UPPER", "Raw_title"]:
        plant(root, schema, proven=True)

    result = db_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "No orphaned tables found" in result.output
    assert set(tables_by_schema(root)) == {"raw_upper", "raw_title"}
