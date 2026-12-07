"""tests/unit/test_web_sync_task_followup.py

The Sources page / upload sync (`run_sync_task`): a sync refused because the source is already
syncing is run once more when the source is free, and a sync whose process died does not leave
its execution row `running`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dango.ingestion.source_lock import source_sync_lock
from dango.web.routes import sync as sync_routes

BUSY = {
    "phase": "failed",
    "error": "Source 'orders' was not synced: a sync of this source is already running",
    "error_type": "already_running",
}
OK = {"phase": "completed"}
CRASH = {"error": "Sync process terminated unexpectedly (exit code -9)", "phase": "failed"}


def _patches(root: Path, results: list):
    """Patch the sync task's collaborators; poll_sync_status returns *results* in order."""
    launch = MagicMock(return_value=(MagicMock(), "abc123", root / "log"))
    poll = AsyncMock(side_effect=results)
    record_failure = MagicMock()
    stack = [
        patch.object(sync_routes, "get_project_root", return_value=root),
        patch.object(sync_routes, "record_start", return_value=7),
        patch.object(sync_routes, "record_failure_if_running", record_failure),
        patch.object(sync_routes, "append_log_entry"),
        patch.object(sync_routes, "save_sync_history_entry"),
        patch.object(sync_routes.ws_manager, "broadcast", new=AsyncMock()),
        patch("dango.platform.sync_process.launch_sync_subprocess", launch),
        patch("dango.platform.sync_process.poll_sync_status", poll),
        patch("dango.platform.sync_process.cleanup_sync_status"),
    ]
    return stack, launch, record_failure


def _run(root: Path, results: list, scenario):
    stack, launch, record_failure = _patches(root, results)
    for p in stack:
        p.start()
    try:
        asyncio.run(scenario())
    finally:
        for p in reversed(stack):
            p.stop()
    return launch, record_failure


@pytest.mark.unit
class TestRefusedSyncIsRerun:
    def test_a_refused_sync_runs_once_more_when_the_source_is_free(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            with patch.object(sync_routes, "_RERUN_POLL_SECONDS", 0.01, create=True):
                await sync_routes.run_sync_task("orders", False, None, None, rerun_if_busy=True)
                await asyncio.sleep(0.3)

        launch, _ = _run(tmp_path, [(False, BUSY), (True, OK)], scenario)
        assert launch.call_count == 2

    def test_several_refusals_queue_one_rerun(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            with patch.object(sync_routes, "_RERUN_POLL_SECONDS", 0.01, create=True):
                await sync_routes.run_sync_task("orders", False, None, None)
                await sync_routes.run_sync_task("orders", False, None, None, rerun_if_busy=True)
                await asyncio.sleep(0.3)

        launch, _ = _run(tmp_path, [(False, BUSY), (False, BUSY), (True, OK)], scenario)
        assert launch.call_count == 3  # two refused, one re-run

    def test_the_rerun_waits_while_the_source_is_syncing(self, tmp_path: Path) -> None:
        stack, launch, _ = _patches(tmp_path, [(False, BUSY), (True, OK)])

        async def scenario() -> None:
            with patch.object(sync_routes, "_RERUN_POLL_SECONDS", 0.01, create=True):
                with source_sync_lock(tmp_path, "orders") as busy:
                    assert busy is None
                    await sync_routes.run_sync_task("orders", False, None, None, rerun_if_busy=True)
                    await asyncio.sleep(0.2)
                    assert launch.call_count == 1  # still held: no re-run yet
                await asyncio.sleep(0.3)

        for p in stack:
            p.start()
        try:
            asyncio.run(scenario())
        finally:
            for p in reversed(stack):
                p.stop()
        assert launch.call_count == 2

    def test_another_failure_is_not_rerun(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            with patch.object(sync_routes, "_RERUN_POLL_SECONDS", 0.01, create=True):
                await sync_routes.run_sync_task("orders", False, None, None, rerun_if_busy=True)
                await asyncio.sleep(0.2)

        launch, _ = _run(tmp_path, [(False, {"phase": "failed", "error": "bad key"})], scenario)
        assert launch.call_count == 1

    def test_a_sources_page_click_is_not_rerun(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            with patch.object(sync_routes, "_RERUN_POLL_SECONDS", 0.01, create=True):
                await sync_routes.run_sync_task("orders", False, None, None)
                await asyncio.sleep(0.2)

        launch, _ = _run(tmp_path, [(False, BUSY), (True, OK)], scenario)
        assert launch.call_count == 1

    @pytest.mark.parametrize(
        "args", [(True, None, None), (False, "2026-01-01", None), (False, None, "2026-02-01")]
    )
    def test_a_full_refresh_or_date_range_sync_is_not_rerun(self, tmp_path: Path, args) -> None:
        async def scenario() -> None:
            with patch.object(sync_routes, "_RERUN_POLL_SECONDS", 0.01, create=True):
                await sync_routes.run_sync_task("orders", *args, rerun_if_busy=True)
                await asyncio.sleep(0.2)

        launch, _ = _run(tmp_path, [(False, BUSY), (True, OK)], scenario)
        assert launch.call_count == 1


@pytest.mark.unit
class TestCrashedSyncRowIsClosed:
    def test_a_sync_process_that_died_marks_its_row_failed(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            await sync_routes.run_sync_task("orders", False, None, None)

        _, record_failure = _run(tmp_path, [(False, CRASH)], scenario)
        record_failure.assert_called_once()
        assert record_failure.call_args.args[1] == 7
        assert "terminated unexpectedly" in record_failure.call_args.args[2]
