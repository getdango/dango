"""tests/unit/test_initial_sync_transform_failure.py

The cloud initial sync must not count a source as synced when its dbt transform failed. The sync
runs in a sync subprocess, which reports a failed dbt transform as a failed sync.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dango.web.routes.initial_sync import _sync_single_source

pytestmark = pytest.mark.unit


def _run(tmp_path: Path, success: bool, result: dict[str, Any]) -> None:
    process = MagicMock()
    with (
        patch("dango.config.helpers.load_config") as load,
        patch("dango.platform.scheduling.history.record_start", return_value=1),
        patch("dango.platform.scheduling.history_close.record_failure_if_running"),
        patch(
            "dango.platform.sync_process.launch_sync_subprocess",
            return_value=(process, "s1", None),
        ),
        patch(
            "dango.platform.sync_process.poll_sync_status",
            new_callable=AsyncMock,
            return_value=(success, result),
        ),
    ):
        load.return_value.sources.get_source.return_value = MagicMock()
        asyncio.run(_sync_single_source(tmp_path, "src1"))


def test_failed_transform_marks_the_source_failed(tmp_path: Path) -> None:
    from dango.utils.sync_history import save_sync_history_entry

    # the sync process stored the reason in the source's history; its status says only dbt failed
    save_sync_history_entry(
        tmp_path, "src1", {"timestamp": "now", "status": "failed", "transform_error": "dbt skipped"}
    )
    result = {"phase": "failed", "error": "dbt models failed", "dbt_error": True}
    with pytest.raises(RuntimeError, match="dbt skipped"):
        _run(tmp_path, False, result)


def test_failed_transform_without_a_stored_reason_says_dbt_failed(tmp_path: Path) -> None:
    result = {"phase": "failed", "error": "dbt models failed", "dbt_error": True}
    with pytest.raises(RuntimeError, match="dbt models failed"):
        _run(tmp_path, False, result)


def test_successful_and_skipped_transforms_pass(tmp_path: Path) -> None:
    _run(tmp_path, True, {"phase": "completed", "status": "success"})
    _run(tmp_path, True, {"phase": "completed", "status": "success", "skip_dbt": True})
