"""tests/unit/test_source_lock_refusal_text.py

The text a sync is refused with while a restore holds the source names no command: the same
holder record is written by the local ``dango backup restore`` and by the server-side restore,
so naming one command was wrong for the other.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dango.ingestion.source_lock import source_sync_lock

pytestmark = pytest.mark.unit


def test_a_sync_refused_during_a_restore_says_a_restore_is_running(tmp_path: Path) -> None:
    with source_sync_lock(tmp_path, "orders", "restore") as held:
        assert held is None
        with source_sync_lock(tmp_path, "orders", "sync") as refusal:
            assert refusal is not None
    assert "a restore of this project is running" in refusal
    assert "dango backup restore" not in refusal
    assert "Nothing was loaded or changed" in refusal


def test_a_restore_refused_during_a_restore_names_no_command(tmp_path: Path) -> None:
    with source_sync_lock(tmp_path, "orders", "restore"):
        with source_sync_lock(tmp_path, "orders", "restore") as refusal:
            assert refusal is not None
    assert "Another restore of this project is running" in refusal
    assert "dango backup restore" not in refusal
    assert "Nothing was restored." in refusal
