"""tests/unit/test_row_count_anomaly_history.py

Sync history can record a row count as null: it must not fail a sync that loaded its data.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from dango.config.models import DataSource, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.utils.sync_history import load_sync_history, save_sync_history_entry
from tests.factories.refresh_cursor_runs import NAME, cursors, events, source, table_ids

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def run(runner: DltPipelineRunner, rows: int, **kwargs: Any) -> dict[str, Any]:
    """One `run_source` of a registry source (real dlt, real DuckDB, real sync history)."""
    config = DataSource(name=NAME, type=SourceType.CHESS)
    with (
        patch(
            "dango.ingestion.dlt_runner.get_source_metadata",
            return_value={"dlt_package": "fixture", "dlt_function": "fixture_func"},
        ),
        patch.object(runner, "_check_dependencies", return_value=(True, [])),
        patch.object(runner, "_build_source_config", return_value={}),
        patch.object(runner, "_load_dlt_source", return_value=source(events(rows))),
        patch.object(runner, "_check_oauth_token_expiry", return_value=None),
        patch.object(runner, "_inject_oauth_credentials", side_effect=lambda t, k: k),
    ):
        return runner.run_source(config, **kwargs)


def test_plain_syncs_after_a_staged_full_refresh_succeed(tmp_path: Path) -> None:
    runner = DltPipelineRunner(tmp_path)
    assert run(runner, 5)["status"] == "success"
    assert run(runner, 8, full_refresh=True)["status"] == "success"
    # The refresh records no total: this is the entry the next sync has to read.
    assert load_sync_history(tmp_path, NAME, limit=1)[0]["total_row_count"] is None

    for rows in (10, 12):
        result = run(runner, rows)
        assert result["status"] == "success", result.get("error")
        assert table_ids(runner, "events") == list(range(1, rows + 1))
        assert cursors() == {"events": rows}
        assert load_sync_history(tmp_path, NAME, limit=1)[0]["total_row_count"] == rows


def anomaly(tmp_path: Path, entries: list[dict[str, Any]], total: int) -> dict[str, Any] | None:
    """Run the check against history `entries` (oldest first) as they are stored on disk."""
    for entry in entries:
        save_sync_history_entry(tmp_path, NAME, {"status": "success", **entry})
    return DltPipelineRunner(tmp_path)._check_row_count_anomaly(NAME, total_rows=total)


@pytest.mark.parametrize(
    "newest",
    [
        {"total_row_count": None, "rows_processed": None},
        {"total_row_count": None, "rows_processed": 0},
        {"total_row_count": None},
        {"rows_processed": None},
        {},
    ],
    ids=["both-null", "null-total-zero-rows", "null-total-only", "null-rows-only", "no-counts"],
)
def test_an_entry_without_a_count_is_skipped_for_an_older_real_one(
    tmp_path: Path, newest: dict[str, Any]
) -> None:
    found = anomaly(tmp_path, [{"total_row_count": 1000}, newest], total=100)
    assert found is not None
    assert "previous 1,000" in found["message"]


@pytest.mark.parametrize(
    "entry",
    [
        {"total_row_count": None, "rows_processed": 1000},
        {"total_row_count": 1000, "rows_processed": None},
    ],
    ids=["null-total", "null-rows"],
)
def test_the_other_count_of_the_same_entry_is_still_used(
    tmp_path: Path, entry: dict[str, Any]
) -> None:
    found = anomaly(tmp_path, [{"total_row_count": 50}, entry], total=100)
    assert found is not None
    assert "dropped" in found["message"]
    assert "previous 1,000" in found["message"]


def test_history_with_only_null_counts_gives_no_baseline(tmp_path: Path) -> None:
    entries = [{"total_row_count": None, "rows_processed": None}] * 5
    assert anomaly(tmp_path, entries, total=100) is None


def test_zero_rows_is_still_reported_past_a_null_entry(tmp_path: Path) -> None:
    entries = [{"total_row_count": 500}, {"total_row_count": None, "rows_processed": None}]
    found = anomaly(tmp_path, entries, total=0)
    assert found is not None
    assert found["level"] == "error"


def test_the_warehouse_total_is_read_when_none_is_passed(tmp_path: Path) -> None:
    runner = DltPipelineRunner(tmp_path)
    con = duckdb.connect(str(runner.duckdb_path))
    con.execute(f'CREATE SCHEMA "raw_{NAME}"')
    con.execute(f'CREATE TABLE "raw_{NAME}".events AS SELECT * FROM range(100)')
    con.close()
    save_sync_history_entry(
        tmp_path, NAME, {"status": "success", "total_row_count": None, "rows_processed": 1000}
    )
    found = runner._check_row_count_anomaly(NAME)
    assert found is not None
    assert found["total_row_count"] == 100
