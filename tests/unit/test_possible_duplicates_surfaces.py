"""tests/unit/test_possible_duplicates_surfaces.py

The possible-duplicates warning shows in sync output, history, status, web and MCP until cleared.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner

pytestmark = pytest.mark.unit

NAME = "ev"
RECORD = Path(".dango") / "state" / "possible_duplicates" / f"{NAME}.json"
SAVED = {
    "version": 1,
    "source": NAME,
    "dataset": "raw_ev",
    "first_seen": "2026-12-06T00:00:00+00:00",
    "tables": {"log": ["1765000000.123"]},
}


def save_record(project: Path, content: str | None = None) -> Path:
    path = project / RECORD
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if content is not None else json.dumps(SAVED), encoding="utf-8")
    return path


def native_config() -> DataSource:
    return DataSource(
        name=NAME,
        type=SourceType.DLT_NATIVE,
        dlt_native=DltNativeConfig(source_module="m", source_function="f", function_kwargs={}),
    )


def registry_config() -> DataSource:
    return DataSource(name=NAME, type=SourceType.CHESS)


def run_source(
    project: Path,
    outcome: dict[str, Any] | None,
    full_refresh: bool,
    raising: BaseException | None = None,
    config: DataSource | None = None,
) -> tuple[Any, str]:
    """Run ``run_source`` with the sync itself replaced: it returns *outcome* or raises *raising*."""
    runner = DltPipelineRunner(project)
    sync = {"side_effect": raising} if raising is not None else {"return_value": outcome}
    with (
        patch.object(runner, "_check_dependencies", return_value=(True, [])),
        patch.object(runner, "_run_dlt_native_source", **sync),
        patch.object(runner, "_run_dlt_source", **sync),
        patch("dango.ingestion.dlt_runner.console") as printed,
    ):
        result = runner.run_source(config or native_config(), full_refresh=full_refresh)
    output = "\n".join(str(c.args[0]) for c in printed.print.call_args_list if c.args)
    return result, output


def history(project: Path) -> list[dict[str, Any]]:
    return json.loads((project / ".dango" / "history" / f"{NAME}.json").read_text("utf-8"))


SUCCESS = {"status": "success", "source": NAME, "rows_loaded": 3}


class TestSyncOutputAndHistory:
    def test_plain_sync_shows_and_records_the_active_warning(self, tmp_path: Path) -> None:
        save_record(tmp_path)
        result, output = run_source(tmp_path, dict(SUCCESS), full_refresh=False)

        assert result["possible_duplicates"] == ["raw_ev.log"]
        assert "clear-duplicate-warning ev" in output
        assert '"raw_ev"."log"' in output
        entry = history(tmp_path)[-1]
        assert entry["possible_duplicates"]["tables"] == ["raw_ev.log"]
        assert "sometimes legitimate" in entry["possible_duplicates"]["message"]
        assert (tmp_path / RECORD).exists()

    def test_successful_full_refresh_clears_it(self, tmp_path: Path) -> None:
        save_record(tmp_path)
        # A staged full refresh names the tables it reloaded (here, the warned table)
        refreshed = {**SUCCESS, "_refreshed": {"dataset": "raw_ev", "tables": ["log"]}}
        result, _ = run_source(tmp_path, refreshed, full_refresh=True)

        assert result["status"] == "success"
        assert not (tmp_path / RECORD).exists()
        assert "possible_duplicates" not in result
        assert "_refreshed" not in history(tmp_path)[-1]
        assert "possible_duplicates" not in history(tmp_path)[-1]

    @pytest.mark.parametrize("status", ["failed", "partial", "interrupted"])
    def test_full_refresh_that_did_not_succeed_keeps_it(self, tmp_path: Path, status: str) -> None:
        save_record(tmp_path)
        outcome = {"status": status, "source": NAME, "rows_loaded": 0, "error": "boom"}
        result, _ = run_source(tmp_path, outcome, full_refresh=True)

        assert (tmp_path / RECORD).exists()
        assert result["possible_duplicates"] == ["raw_ev.log"]

    @pytest.mark.parametrize("config", [native_config, registry_config])
    def test_timed_out_sync_shows_and_records_it(self, tmp_path: Path, config: Any) -> None:
        from dango.exceptions import SyncTimeoutError

        save_record(tmp_path)
        result, output = run_source(
            tmp_path, None, False, raising=SyncTimeoutError("took too long"), config=config()
        )

        assert result["status"] == "failed"
        assert result["possible_duplicates"] == ["raw_ev.log"]
        assert "clear-duplicate-warning ev" in output
        assert history(tmp_path)[-1]["possible_duplicates"]["tables"] == ["raw_ev.log"]

    def test_sync_that_raised_shows_and_records_it(self, tmp_path: Path) -> None:
        save_record(tmp_path)
        result, output = run_source(tmp_path, None, True, raising=RuntimeError("boom"))

        assert result["status"] == "failed"
        assert result["possible_duplicates"] == ["raw_ev.log"]
        assert "clear-duplicate-warning ev" in output
        assert history(tmp_path)[-1]["possible_duplicates"]["tables"] == ["raw_ev.log"]
        assert (tmp_path / RECORD).exists(), "a failed full refresh keeps the warning"

    def test_no_warning_no_field(self, tmp_path: Path) -> None:
        result, output = run_source(tmp_path, dict(SUCCESS), full_refresh=False)

        assert "possible_duplicates" not in result
        assert "possible_duplicates" not in history(tmp_path)[-1]
        assert "clear-duplicate-warning" not in output


class TestClearCommand:
    def invoke(self, project: Path, name: str = NAME) -> Any:
        importlib.import_module("dango.cli.main")  # registers the source subcommands
        from dango.cli.commands.source import source

        with patch("dango.cli.utils.require_project_context", return_value=project):
            return CliRunner().invoke(
                source, ["clear-duplicate-warning", name], obj={"project_root": str(project)}
            )

    def test_clears_a_saved_warning(self, tmp_path: Path) -> None:
        save_record(tmp_path)
        result = self.invoke(tmp_path)

        assert result.exit_code == 0, result.output
        assert not (tmp_path / RECORD).exists()
        assert "raw_ev.log" in result.output

    def test_nothing_to_clear(self, tmp_path: Path) -> None:
        result = self.invoke(tmp_path)

        assert result.exit_code == 0, result.output
        assert "No possible-duplicates warning" in result.output

    def test_name_that_is_not_one_path_component_is_refused(self, tmp_path: Path) -> None:
        save_record(tmp_path)
        result = self.invoke(tmp_path, "../ev")

        assert result.exit_code != 0
        assert (tmp_path / RECORD).exists()


def invoke_status(project: Path) -> Any:
    from dango.cli.commands.platform import status

    config = MagicMock()
    config.project.name = "p"
    config.project.organization = None
    config.platform.metabase_port = 3001
    config.platform.auto_sync = False
    loader = MagicMock()
    loader.return_value.load_config.return_value = config
    net = MagicMock()
    net.return_value.get_project_info.return_value = None
    net.return_value.list_projects.return_value = {}
    nginx = MagicMock()
    nginx.return_value.is_running.return_value = False
    docker = MagicMock()
    docker.return_value.get_service_status.return_value = {}
    fastapi = {
        "running": False,
        "pid": None,
        "port": 8800,
        "url": "http://localhost:8800",
        "log_file": project / ".dango" / "web.log",
    }
    with (
        patch("dango.cli.utils.require_project_context", return_value=project),
        patch("dango.config.ConfigLoader", loader),
        patch("dango.platform.DockerManager", docker),
        patch("dango.platform.network.NetworkConfig", net),
        patch("dango.platform.network.NginxManager", nginx),
        patch("dango.cli.helpers.process_manager.get_fastapi_status", return_value=fastapi),
        patch(
            "dango.platform.watcher_lifecycle.get_watcher_status", return_value={"running": False}
        ),
        patch("dango.config.helpers.is_running_on_cloud", return_value=False),
        patch("dango.cli.commands.upgrade.get_latest_version_cached", return_value=None),
    ):
        return CliRunner().invoke(status, obj={"project_root": str(project)})


class TestStatus:
    def test_status_shows_the_warning(self, tmp_path: Path) -> None:
        save_record(tmp_path)
        result = invoke_status(tmp_path)

        assert "may be in the warehouse twice" in result.output
        assert "clear-duplicate-warning ev" in result.output

    def test_status_without_a_warning_says_nothing_about_it(self, tmp_path: Path) -> None:
        result = invoke_status(tmp_path)

        assert "warehouse twice" not in result.output

    def test_unreadable_record_still_warns(self, tmp_path: Path) -> None:
        save_record(tmp_path, "{not json")
        result = invoke_status(tmp_path)

        assert "may be in the warehouse twice" in result.output
        assert "cannot be read" in result.output


@pytest.fixture
def web_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from dango.web.app import app

    monkeypatch.setattr(app.state, "project_root", tmp_path, raising=False)
    return tmp_path


class TestWebAndMcp:
    @pytest.mark.anyio
    async def test_source_status_carries_the_warning(self, web_project: Path) -> None:
        from dango.web.helpers import get_source_status_data

        save_record(web_project)
        status = await get_source_status_data({"name": NAME, "type": "dlt_native"})

        assert status.possible_duplicates == ["raw_ev.log"]
        assert status.possible_duplicates_message is not None
        assert "sometimes legitimate" in status.possible_duplicates_message
        assert status.needs_attention is True

    @pytest.mark.anyio
    async def test_source_status_without_a_warning(self, web_project: Path) -> None:
        from dango.web.helpers import get_source_status_data

        status = await get_source_status_data({"name": NAME, "type": "dlt_native"})

        assert status.possible_duplicates is None
        assert status.needs_attention is False

    @pytest.mark.anyio
    async def test_source_detail_carries_the_warning(
        self, web_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.web.routes import sources as routes

        save_record(web_project)
        monkeypatch.setattr(routes, "load_sources_config", lambda: [{"name": NAME, "type": "x"}])
        details = await routes.get_source_details(NAME, user=MagicMock())

        assert details["possible_duplicates"] == ["raw_ev.log"]
        assert "clear-duplicate-warning ev" in str(details["possible_duplicates_message"])

    @pytest.mark.anyio
    async def test_mcp_list_sources_carries_the_warning(
        self, web_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.cli.commands import mcp_server

        save_record(web_project)
        monkeypatch.setattr(mcp_server, "_get_project_root", lambda: web_project)
        monkeypatch.setattr(
            "dango.web.helpers.load_sources_config", lambda: [{"name": NAME, "type": "x"}]
        )
        listed = await mcp_server.list_sources()

        assert listed[0]["possible_duplicates"] == ["raw_ev.log"]
        assert "sometimes legitimate" in listed[0]["possible_duplicates_message"]
