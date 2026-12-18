"""tests/unit/test_reporting_display.py

Schedule source errors, sync history status labels and the row count dashboard card show what was recorded.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from dango.utils.pipeline_health import materialize_pipeline_health
from dango.visualization.metabase import DASHBOARD_QUERIES

_APP_JS = Path(__file__).parents[2] / "dango" / "web" / "static" / "js" / "app.js"
_SECRET = "canary-reporting-secret-7d2b"


def _write_history(root: Path, source_name: str, entries: list[dict[str, Any]]) -> None:
    """Write a history file as is (no redaction on save)."""
    history_dir = root / ".dango" / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    (history_dir / f"{source_name}.json").write_text(json.dumps(entries), encoding="utf-8")


@pytest.mark.unit
class TestScheduleSourceErrors:
    def test_error_text_comes_from_error_message_and_is_redacted(self, tmp_path: Path) -> None:
        from dango.web.routes.schedules import _get_source_errors

        (tmp_path / ".env").write_text(f"SOURCE_API_VALUE={_SECRET}\n", encoding="utf-8")
        started = "2026-01-02T03:04:05+00:00"
        _write_history(
            tmp_path,
            "orders",
            [
                {
                    "timestamp": started,
                    "status": "failed",
                    "error_message": f"login refused for {_SECRET}",
                }
            ],
        )
        _write_history(
            tmp_path,
            "customers",
            [{"timestamp": started, "status": "success", "error_message": None}],
        )

        with patch("dango.web.helpers.get_project_root", return_value=tmp_path):
            errors = _get_source_errors(["orders", "customers"], started)

        assert errors == {
            "orders": {"status": "failed", "error": "login refused for [REDACTED]"},
            "customers": {"status": "success", "error": None},
        }


_JS_HARNESS = """
const elements = {};
const document = {
    getElementById: id => elements[id] ||= {
        innerHTML: '', textContent: '', classList: { add() {}, remove() {} },
    },
};
const escapeHtml = value => String(value);
const formatRelativeTime = value => value;
const entries = __ENTRIES__;
const fetch = async () => ({ ok: true, json: async () => ({ history: entries }) });
__SOURCE__
openSyncHistory('orders').then(() => {
    renderSourceHistory(entries);
    console.log(JSON.stringify({
        popup: elements['sync-history-body'].innerHTML,
        detail: elements['detail-history'].innerHTML,
    }));
});
"""


def _badges(statuses: list[str]) -> dict[str, list[tuple[str, str]]]:
    """Run app.js's two history renderers in node; return (colour, label) per row."""
    source = _APP_JS.read_text(encoding="utf-8")
    section = source[source.index("function closeSourceDetail()") : source.index("// dbt Models")]
    entries = [{"status": status, "timestamp": "2026-01-02T03:04:05+00:00"} for status in statuses]
    script = _JS_HARNESS.replace("__ENTRIES__", json.dumps(entries)).replace("__SOURCE__", section)
    run = subprocess.run(
        ["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60
    )
    assert run.returncode == 0, run.stderr
    rendered = json.loads(run.stdout)
    badge = re.compile(r'rounded-full bg-(\w+)-100 text-\w+-800">([^<]*)<')
    return {view: badge.findall(html) for view, html in rendered.items()}


@pytest.mark.unit
class TestSyncHistoryStatusLabels:
    def test_each_status_has_its_own_label(self) -> None:
        badges = _badges(["success", "partial", "interrupted", "failed", "error"])

        assert badges["popup"] == [
            ("green", "OK"),
            ("yellow", "Partial"),
            ("gray", "Interrupted"),
            ("red", "Fail"),
            ("red", "Fail"),
        ]
        assert badges["detail"] == [
            ("green", "Success"),
            ("yellow", "Partial"),
            ("gray", "Interrupted"),
            ("red", "Failed"),
            ("red", "Failed"),
        ]


@pytest.mark.unit
class TestRowCountCard:
    """``rows_processed`` is the size of the tables a sync loaded, not the rows it added."""

    def test_repeated_syncs_do_not_add_up(self, tmp_path: Path) -> None:
        (tmp_path / ".dango").mkdir()
        (tmp_path / ".dango" / "project.yml").write_text(
            "project:\n  name: test\n  created_by: test\n  purpose: test\n", encoding="utf-8"
        )
        (tmp_path / ".dango" / "sources.yml").write_text(
            "version: '1.0'\nsources:\n"
            "  - name: orders\n    type: csv\n    csv:\n      directory: a\n"
            "  - name: customers\n    type: csv\n    csv:\n      directory: b\n",
            encoding="utf-8",
        )
        # Mid-morning UTC, so the calendar day is the same in nearly every local time zone
        base = datetime.now(timezone.utc).replace(hour=10, minute=0, second=0, microsecond=0)

        def entry(days_ago: int, minute: int, rows: int, status: str = "success") -> dict[str, Any]:
            when = base - timedelta(days=days_ago, minutes=-minute)
            return {"timestamp": when.isoformat(), "status": status, "rows_processed": rows}

        _write_history(
            tmp_path,
            "orders",
            [
                entry(5, 0, 100),
                entry(5, 1, 100),
                entry(4, 0, 110),
                entry(4, 1, 0),  # an incremental sync with nothing new loads no table
                entry(3, 0, 999, status="failed"),
            ],
        )
        _write_history(tmp_path, "customers", [entry(5, 0, 50), entry(3, 0, 60)])
        materialize_pipeline_health(tmp_path)

        card = DASHBOARD_QUERIES["row_counts_trend"]
        conn = duckdb.connect(str(tmp_path / "data" / "warehouse.duckdb"), read_only=True)
        try:
            rows = conn.execute(card["sql"]).fetchall()
        finally:
            conn.close()

        assert len(rows) == 30
        assert [(day, value) for day, value in rows if value] == [
            ((base - timedelta(days=5)).date(), 150),
            ((base - timedelta(days=4)).date(), 110),
            ((base - timedelta(days=3)).date(), 60),
        ]
        assert card["name"] == "Rows in Synced Tables by Day"
        assert "not rows added" in card["description"]
