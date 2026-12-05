"""tests/unit/test_full_refresh_confirm.py

The web "Full Refresh" action asks first, and `dango db status` only promises what `db clean` does.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.factories.custom_dataset_projects import db_status, plant, tables_by_schema
from tests.factories.dlt_state_projects import db_clean, entry, isolate_home, project

pytestmark = pytest.mark.unit

_APP_JS = Path(__file__).parents[2] / "dango" / "web" / "static" / "js" / "app.js"
_REMOVE_ALL = "Run 'dango db clean' to remove them"
_REMOVE_RAW = "Run 'dango db clean' to remove the raw tables listed above"
_KEEPS_STAGING = "'dango db clean' does not remove the staging tables listed above"

_JS_HARNESS = """
const seen = { questions: [], calls: [], toasts: [], log: [], statuses: [] };
const activeSyncs = new Map(__SYNCING__);
const activeFileOperations = new Map();
const showToast = message => seen.toasts.push(message);
const addLogEntry = (level, message) => seen.log.push(message);
const updateSourceStatus = (name, status) => seen.statuses.push(status);
const confirm = question => { seen.questions.push(question); return __ANSWER__; };
const apiCall = async (url, method, body) => {
    seen.calls.push({ url, method, body });
    return { success: true };
};
__SOURCE__
triggerFullRefresh('orders').then(() => {
    seen.syncing = [...activeSyncs.keys()];
    console.log(JSON.stringify(seen));
});
"""


def _full_refresh(*, answer: bool, syncing: tuple[str, ...] = ()) -> dict[str, Any]:
    """Run app.js's `triggerFullRefresh('orders')` in node, answering its question with `answer`."""
    source = _APP_JS.read_text(encoding="utf-8")
    start = source.index("async function triggerFullRefresh(")
    section = source[start : source.index("function openDateRangeModal(")]
    script = (
        _JS_HARNESS.replace("__SYNCING__", json.dumps([[name, 0] for name in syncing]))
        .replace("__ANSWER__", json.dumps(answer))
        .replace("__SOURCE__", section)
    )
    run = subprocess.run(
        ["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


class TestWebFullRefreshAsksFirst:
    def test_declining_starts_nothing_and_changes_nothing(self) -> None:
        seen = _full_refresh(answer=False)

        assert len(seen["questions"]) == 1
        assert seen["calls"] == []
        assert seen["syncing"] == []
        assert seen["statuses"] == []
        assert seen["log"] == []
        assert seen["toasts"] == []

    def test_the_question_names_the_source_and_what_is_lost(self) -> None:
        (question,) = _full_refresh(answer=False)["questions"]

        assert '"orders"' in question
        assert "replaced with what the source returns now" in question
        assert "Rows the source can no longer return are lost." in question

    def test_accepting_starts_one_full_refresh(self) -> None:
        seen = _full_refresh(answer=True)

        assert len(seen["questions"]) == 1
        assert seen["calls"] == [
            {"url": "/api/sources/orders/sync", "method": "POST", "body": {"full_refresh": True}}
        ]
        assert seen["syncing"] == ["orders"]

    def test_a_source_that_is_already_syncing_is_not_asked_about(self) -> None:
        seen = _full_refresh(answer=True, syncing=("orders",))

        assert seen["questions"] == []
        assert seen["calls"] == []


class TestDbStatusPromisesOnlyWhatCleanDoes:
    @pytest.fixture(autouse=True)
    def _throwaway_home(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        isolate_home(monkeypatch, tmp_path / "home")

    def test_staging_tables_are_not_promised_to_db_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = project(tmp_path, "p1", entry("keep"))
        plant(root, "staging", ["stg_gone__events"])

        status = db_status(root, monkeypatch)
        clean = db_clean(root, monkeypatch)

        assert status.exit_code == 0, status.output
        assert "stg_gone__events" in status.output
        assert _KEEPS_STAGING in status.output
        assert _REMOVE_ALL not in status.output
        assert _REMOVE_RAW not in status.output
        assert clean.exit_code == 0, clean.output
        assert tables_by_schema(root)["staging"] == ["stg_gone__events"]

    def test_with_raw_and_staging_orphans_each_gets_its_own_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = project(tmp_path, "p1", entry("keep"))
        plant(root, "raw_gone", ["events"], proven=True)
        plant(root, "staging", ["stg_gone__events"])

        status = db_status(root, monkeypatch)
        clean = db_clean(root, monkeypatch)

        assert status.exit_code == 0, status.output
        assert _REMOVE_RAW in status.output
        assert _KEEPS_STAGING in status.output
        assert _REMOVE_ALL not in status.output
        # what the two lines say is what `db clean` then does
        assert clean.exit_code == 0, clean.output
        after = tables_by_schema(root)
        assert "events" not in after.get("raw_gone", [])
        assert after["staging"] == ["stg_gone__events"]

    def test_with_only_raw_orphans_nothing_is_said_about_staging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = project(tmp_path, "p1", entry("keep"))
        plant(root, "raw_gone", ["events"], proven=True)

        status = db_status(root, monkeypatch)

        assert status.exit_code == 0, status.output
        assert _REMOVE_ALL in status.output
        assert _KEEPS_STAGING not in status.output
