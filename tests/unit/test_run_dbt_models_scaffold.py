"""tests/unit/test_run_dbt_models_scaffold.py

`run_dbt_models` checks the dbt scaffold itself, so the scheduler, the web upload route and MCP
(none of which run the CLI's scaffold check) report the missing files instead of a raw
"[Errno 2] No such file or directory" or dbt's own "No dbt_project.yml found".
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from dango.transformation import run_dbt_models
from dango.transformation.failure_report import reason_line


@pytest.fixture
def empty_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project root with no dbt/ directory; dbt itself must never be started."""
    started: list[Any] = []

    def _no_dbt(*args: Any, **kwargs: Any) -> Any:
        started.append(args)
        raise AssertionError("dbt was started on a project without a scaffold")

    monkeypatch.setattr("dango.transformation.subprocess.run", _no_dbt)
    monkeypatch.setattr(
        "dango.platform.common.metabase_lifecycle.stop_metabase_for_writes", lambda root: False
    )
    return tmp_path


def _assert_scaffold_message(text: str) -> None:
    assert "dbt/dbt_project.yml: missing" in text
    assert "Errno" not in text
    assert "No such file" not in text
    assert "model logic error" not in text


@pytest.mark.unit
class TestRunDbtModelsScaffold:
    def test_missing_dbt_dir_returns_scaffold_message(self, empty_project: Path) -> None:
        ok, output = run_dbt_models(empty_project)

        assert ok is False
        _assert_scaffold_message(output)
        assert "dbt/profiles.yml: missing" in output

    def test_missing_dbt_project_yml_only(self, empty_project: Path) -> None:
        (empty_project / "dbt").mkdir()
        (empty_project / "dbt" / "profiles.yml").write_text("p: {}\n")

        ok, output = run_dbt_models(empty_project)

        assert ok is False
        _assert_scaffold_message(output)
        assert "profiles.yml: missing" not in output

    def test_stored_reason_names_the_missing_files(self, empty_project: Path) -> None:
        _ok, output = run_dbt_models(empty_project)

        reason = reason_line(empty_project, output)

        assert "dbt/dbt_project.yml: missing" in reason
        assert "\n" not in reason

    def test_scheduler_coalesced_run_returns_scaffold_message(self, empty_project: Path) -> None:
        from dango.platform.scheduling import jobs

        ok, output = jobs._run_dbt_under_lock(empty_project, "source:x+")

        assert ok is False
        _assert_scaffold_message(output)

    def test_scheduled_dbt_job_reports_scaffold_message(
        self, empty_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.platform.scheduling import jobs

        sent: list[dict[str, Any]] = []
        monkeypatch.setattr(jobs, "_broadcast", lambda event: sent.append(event))
        monkeypatch.setattr(jobs, "_notify", lambda *a, **k: None)
        monkeypatch.setattr(jobs, "_log_execution_event", lambda **k: None)
        monkeypatch.setattr(jobs, "_try_finish_record", lambda *a, **k: None)

        jobs._run_scheduled_dbt_impl("nightly", None, project_root=str(empty_project))

        failed = [e for e in sent if e.get("event") == "dbt_failed"]
        assert len(failed) == 1
        _assert_scaffold_message(failed[0]["error"])

    def test_web_upload_delete_run_reports_scaffold_message(
        self, empty_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.web.routes import upload

        logged: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        monkeypatch.setattr(upload, "get_project_root", lambda: empty_project)
        monkeypatch.setattr(upload, "append_log_entry", lambda entry: logged.append(entry))
        monkeypatch.setattr(upload, "get_source_row_count", lambda name: 0)
        monkeypatch.setattr(upload, "save_sync_history_entry", lambda n, e: history.append(e))
        monkeypatch.setattr(upload.ws_manager, "broadcast", AsyncMock())

        asyncio.run(upload.run_dbt_after_delete("files"))

        assert history and history[0]["status"] == "failed"
        _assert_scaffold_message(history[0]["error_message"])
        assert any("dbt/dbt_project.yml: missing" in e["message"] for e in logged)

    def test_mcp_run_transform_returns_scaffold_message(
        self, empty_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.cli.commands import mcp_operations

        monkeypatch.setattr(mcp_operations, "_get_project_root", lambda: empty_project)
        monkeypatch.setattr(
            "dango.transformation.build_finalize.finalize_dbt_build",
            lambda root, *, success, refresh_metabase=True: MagicMock(),
        )

        result = mcp_operations.run_transform()

        assert result["status"] == "failed"
        _assert_scaffold_message(result["output"])
