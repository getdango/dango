"""tests/unit/test_mcp_dlt_telemetry_refresh.py

dlt starts its usage statistics once per process. The MCP server is a long-running process that
runs syncs in-process, so a dlt telemetry opt-out made while it runs must stop dlt's tracker
before the next sync, not only at the next restart.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from dlt.common.configuration.specs import RuntimeConfiguration
from dlt.common.runtime import anon_tracker
from dlt.common.runtime import telemetry as dlt_telemetry

import dango.telemetry as dango_telemetry
from dango.cli.commands import mcp_operations

pytestmark = pytest.mark.unit

_ENV_VARS = ("DO_NOT_TRACK", "DANGO_TELEMETRY", "RUNTIME__DLTHUB_TELEMETRY")


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Throwaway ~/.dango, no opt-out variables, no network, and dlt telemetry stopped after."""
    saved = dict(os.environ)
    fake_home = tmp_path / "_home"
    config_dir = fake_home / ".dango"
    config_dir.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr(dango_telemetry, "_CONFIG_DIR", config_dir)
    monkeypatch.setattr(dango_telemetry, "_IDENTITY_FILE", config_dir / "telemetry.json")
    monkeypatch.setattr(dango_telemetry, "_GLOBAL_CONFIG_FILE", config_dir / "config.yml")
    for var in (*_ENV_VARS, dango_telemetry._DLT_ENV_WRITTEN_MARKER, *dango_telemetry._CI_ENV_VARS):
        os.environ.pop(var, None)

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise OSError("network disabled in this test")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    dlt_telemetry.stop_telemetry()
    yield fake_home
    dlt_telemetry.stop_telemetry()
    os.environ.clear()
    os.environ.update(saved)


def _start_dlt_telemetry() -> None:
    """What the first dlt pipeline of a process does while telemetry is on."""
    dlt_telemetry.start_telemetry(RuntimeConfiguration(dlthub_telemetry=True))
    assert dlt_telemetry.is_telemetry_started()
    assert anon_tracker._ANON_TRACKER_ENDPOINT is not None


def _opt_out(fake_home: Path) -> None:
    (fake_home / ".dango" / "config.yml").write_text("dlt_telemetry: false\n", encoding="utf-8")


def _tracker_active() -> bool:
    return dlt_telemetry.is_telemetry_started() and anon_tracker._ANON_TRACKER_ENDPOINT is not None


class TestRefreshDltTelemetry:
    def test_an_opt_out_made_after_the_start_stops_the_tracker(self, _isolated: Path) -> None:
        _start_dlt_telemetry()
        _opt_out(_isolated)

        dango_telemetry.refresh_dlt_telemetry(None)

        assert not _tracker_active()
        assert os.environ["RUNTIME__DLTHUB_TELEMETRY"] == "false"

    def test_an_env_opt_out_stops_the_tracker(self, _isolated: Path) -> None:
        _start_dlt_telemetry()
        os.environ["DO_NOT_TRACK"] = "1"

        dango_telemetry.refresh_dlt_telemetry(None)

        assert not _tracker_active()

    def test_telemetry_left_on_keeps_the_tracker(self, _isolated: Path) -> None:
        _start_dlt_telemetry()

        dango_telemetry.refresh_dlt_telemetry(None)

        assert _tracker_active()

    def test_nothing_started_stays_not_started(self, _isolated: Path) -> None:
        _opt_out(_isolated)

        dango_telemetry.refresh_dlt_telemetry(None)

        assert not dlt_telemetry.is_telemetry_started()

    def test_the_next_tracked_call_after_an_opt_out_does_not_start_the_tracker(
        self, _isolated: Path
    ) -> None:
        """dlt's own decorator restarts telemetry from the env after a stop: it must stay off."""
        _start_dlt_telemetry()
        _opt_out(_isolated)
        dango_telemetry.refresh_dlt_telemetry(None)

        @dlt_telemetry.with_telemetry("pipeline", "probe", False)
        def tracked() -> int:
            return 0

        tracked()

        assert anon_tracker._ANON_TRACKER_ENDPOINT is None


class TestMcpRunSync:
    def test_an_opt_out_while_the_server_runs_applies_to_the_next_sync(
        self, _isolated: Path, tmp_path: Path, sample_config: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.config.helpers import save_config

        project = tmp_path / "proj"
        project.mkdir()
        save_config(sample_config, project)
        monkeypatch.setattr(mcp_operations, "_get_project_root", lambda: project)
        monkeypatch.setattr("dango.oauth.validation.validate_before_sync", lambda *a, **k: None)
        seen: list[bool] = []

        def fake_sync(**kwargs: Any) -> dict[str, Any]:
            seen.append(_tracker_active())
            return {"success_count": 1, "failed_count": 0}

        monkeypatch.setattr("dango.ingestion.run_sync", fake_sync)
        _start_dlt_telemetry()  # an earlier sync in this server process, telemetry on
        _opt_out(_isolated)

        mcp_operations.run_sync("test_source")

        assert seen == [False]
