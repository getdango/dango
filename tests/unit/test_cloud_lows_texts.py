"""tests/unit/test_cloud_lows_texts.py

Texts from the 1.0.15 live cloud run (L-1..L-5): each sentence must be true.
"""

from __future__ import annotations

import io

from rich.console import Console

from dango.cli.commands import remote_backup


def test_restore_hint_uses_key_equals_value(monkeypatch):
    """L-4: `remote env set` takes ONE KEY=VALUE argument, so the hint must show that."""
    buffer = io.StringIO()
    monkeypatch.setattr(remote_backup, "console", Console(file=buffer, width=200))
    remote_backup._print_post_restore_credential_guidance()
    out = buffer.getvalue()
    assert "dango remote env set KEY=VALUE" in out
    assert "KEY VALUE" not in out


def _zero_table_run(source_type: str) -> str:
    """What a sync that loaded no tables prints, for a source of the given type."""
    from unittest.mock import MagicMock, patch

    from dango.config.models import SourceType
    from dango.ingestion.dlt_runner import DltPipelineRunner

    buffer = io.StringIO()
    load_info = MagicMock()
    load_info.metrics = {}
    load_info.dataset_name = "raw_x"
    with patch("dango.ingestion.dlt_runner.console", Console(file=buffer, width=2000)):
        runner = DltPipelineRunner.__new__(DltPipelineRunner)
        stats = runner._extract_load_stats(load_info)
        runner._warn_no_tables_loaded(stats, SourceType(source_type))
    return buffer.getvalue()


def test_property_id_hint_only_for_ga4():
    """L-3: a custom dlt source with 0 rows must not be told to check a GA4 property ID."""
    assert "no data tables were loaded" in _zero_table_run("dlt_native")
    assert "property ID" not in _zero_table_run("dlt_native")
    assert "property ID" not in _zero_table_run("stripe")
    assert "property ID" in _zero_table_run("google_analytics")


def test_slack_row_line_says_rows_in_tables():
    """L-2: the count is the rows, after the sync, of the tables this sync loaded."""
    from dango.platform.notifications.slack import _build_body
    from dango.platform.notifications.webhook import EventType, WebhookPayload

    body = _build_body(
        WebhookPayload(event_type=EventType.SYNC_COMPLETED, schedule_name="s", rows_loaded=7)
    )
    assert "*Rows in the tables this sync loaded:* 7" in body
    assert "Rows loaded" not in body


def test_no_sync_line_claims_rows_were_loaded():
    """L-2: no sync line says 'Loaded N rows' or 'Completed: N rows' (the count is a table total)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "dango"
    text = (root / "ingestion" / "dlt_runner.py").read_text(encoding="utf-8")
    assert "✓ Loaded {rows_loaded" not in text
    jobs = (root / "platform" / "scheduling" / "jobs.py").read_text(encoding="utf-8")
    assert "Completed: {total_rows} rows (" not in jobs
