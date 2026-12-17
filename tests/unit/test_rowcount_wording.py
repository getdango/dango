"""tests/unit/test_rowcount_wording.py

The row count in a sync message is the row count, after the sync, of the tables THIS sync loaded
into (`_extract_load_stats`), not what the source holds in total: a plain sync that adds nothing to
an append table does not count that table. Every place that prints the number says so, the same way.
"""

from __future__ import annotations

import io
import re
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import pytest
from rich.console import Console

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import run_sync
from tests.factories.dlt_state_projects import FIXTURE_MODULE, isolate_home
from tests.factories.empty_guard_runs import resource

pytestmark = pytest.mark.unit

PHRASE = "rows in the tables this sync loaded"
OLD = ("tables hold", "Tables now hold", "Rows in tables")
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def _toy_source(new_events: list[dict[str, int]]) -> Any:
    """replace `items` (2 rows) + incremental append `events` (whatever is new this time)."""
    import dlt

    @dlt.source(name="toy")
    def _src() -> Any:
        yield resource("items", [{"id": 1}, {"id": 2}], "replace")

        @dlt.resource(name="events", write_disposition="append", primary_key="id")
        def _events(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
            yield from [e for e in new_events if e["id"] > cursor.start_value]

        yield _events

    return _src()


def _sync_toy(root: Path, new_events: list[dict[str, int]]) -> tuple[str, list[str], dict]:
    """One `run_sync` of a dlt_native source `toy`; returns console text, activity messages, summary."""
    source = _toy_source(new_events)
    buffer = io.StringIO()
    activity: list[str] = []
    module = types.SimpleNamespace(make=lambda: source)
    entry = DataSource(
        name="toy",
        type=SourceType.DLT_NATIVE,
        dlt_native=DltNativeConfig(**FIXTURE_MODULE, function_kwargs={}),
    )
    import importlib

    real_import = importlib.import_module

    def _import(name: str, *a: Any, **k: Any) -> Any:
        return module if name == "fixture_module" else real_import(name, *a, **k)

    generator = MagicMock()
    generator.return_value.generate_all_models.return_value = {}
    with (
        patch("dango.ingestion.dlt_runner.console", Console(file=buffer, width=4000)),
        patch("dango.ingestion.dlt_runner.importlib.import_module", side_effect=_import),
        patch("dango.transformation.generator.DbtModelGenerator", generator),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
        patch(
            "dango.utils.activity_log.log_activity",
            side_effect=lambda *a, **k: activity.append(str(k.get("message", a[-1] if a else ""))),
        ),
    ):
        summary = run_sync(root, [entry], skip_dbt=True)
    return buffer.getvalue(), activity, summary


def _warehouse_rows(root: Path) -> int:
    con = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return sum(
            con.execute(f'SELECT COUNT(*) FROM "raw_toy"."{t}"').fetchone()[0]
            for t in ("items", "events")
        )
    finally:
        con.close()


def test_second_plain_sync_message_is_true(tmp_path: Path) -> None:
    """First sync: 5 rows in the 2 tables loaded. Second sync adds no event: only `items` loaded."""
    (tmp_path / "data").mkdir()
    events = [{"id": 1}, {"id": 2}, {"id": 3}]
    first, first_log, _ = _sync_toy(tmp_path, events)
    assert f"5 {PHRASE}" in first
    assert any(f"5 {PHRASE}" in m for m in first_log), first_log

    second, second_log, _ = _sync_toy(tmp_path, events)
    flat = " ".join(second.split())
    # the warehouse still holds 5; the message says 2 and says which tables the 2 is about
    assert _warehouse_rows(tmp_path) == 5
    assert f"2 {PHRASE}" in flat
    assert f"Synced toy: 2 {PHRASE}" in flat
    assert any(f"2 {PHRASE}" in m for m in second_log), second_log
    for text in (flat, *second_log):
        assert not any(old in text for old in OLD), text


def test_partial_cli_line_uses_the_same_words(tmp_path: Path) -> None:
    text = (REPO / "dango" / "ingestion" / "dlt_runner.py").read_text(encoding="utf-8")
    assert "Partially synced {escape(source_name)}: " in text
    flat = re.sub(r"\s+", " ", text)
    assert flat.count(PHRASE.replace("rows", "{rows_loaded:,} rows", 1)) >= 6


def test_no_old_wording_is_left_in_the_code() -> None:
    for rel in (
        "dango/ingestion/dlt_runner.py",
        "dango/platform/scheduling/jobs.py",
        "dango/platform/notifications/slack.py",
        "dango/web/templates/sources.html",
    ):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert not any(old in text for old in OLD), rel


def test_schedule_log_line() -> None:
    text = (REPO / "dango" / "platform" / "scheduling" / "jobs.py").read_text(encoding="utf-8")
    assert f'f"Completed: {{total_rows}} {PHRASE} ' in text


def test_slack_label() -> None:
    from dango.platform.notifications.slack import _build_body
    from dango.platform.notifications.webhook import EventType, WebhookPayload

    body = _build_body(
        WebhookPayload(event_type=EventType.SYNC_COMPLETED, schedule_name="s", rows_loaded=7)
    )
    assert "*Rows in the tables this sync loaded:* 7" in body


def test_web_history_column_header() -> None:
    html = (REPO / "dango" / "web" / "templates" / "sources.html").read_text(encoding="utf-8")
    assert '<th class="px-4 py-2">Rows in the tables this sync loaded</th>' in html


def test_mcp_history_doc_explains_rows_processed() -> None:
    from dango.cli.commands import mcp_server

    doc = " ".join((mcp_server.get_sync_history.__doc__ or "").split())
    assert f"rows_processed ({PHRASE}" in doc
