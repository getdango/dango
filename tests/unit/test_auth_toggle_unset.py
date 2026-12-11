"""tests/unit/test_auth_toggle_unset.py

An auth.yml without a usable ``enabled`` value keeps sign-in on once sign-in is set up.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner
from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect

from dango.auth.admin import is_auth_explicitly_disabled
from dango.auth.models import Role
from dango.cli.helpers.bind_host import resolve_bind_host
from dango.cli.main import cli
from tests.factories.auth_app_factories import AuthProject, build_client

NO_VALUE = [
    "",
    "# only a comment\n",
    "{}\n",
    "other: 1\n",
    "enabled:\n",
    "enabled: null\n",
    "enabled: ''\n",
    "enabled: []\n",
    "enabled: {}\n",
    "false\n",
]
EXPLICIT_OFF = ["enabled: false\n", "enabled: no\n", "enabled: off\n", "enabled: 0\n"]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AuthProject:
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    project = AuthProject(tmp_path)
    (tmp_path / ".dango" / "project.yml").write_text("project:\n  name: test\n", encoding="utf-8")
    return project


def _cli(project: AuthProject, *args: str, answers: str = "") -> str:
    with patch("dango.cli.utils.find_project_root", return_value=project.root):
        result = CliRunner().invoke(cli, ["auth", *args], input=answers)
    assert result.exit_code == 0, result.output
    return " ".join(click.unstyle(result.output).split())


@pytest.mark.unit
class TestRequests:
    @pytest.mark.parametrize("text", NO_VALUE)
    def test_no_value_requires_sign_in(self, project: AuthProject, text: str) -> None:
        project.create_db()
        project.write_toggle(text)

        assert build_client(project.root).get("/api/probe").status_code == 401

    def test_no_value_accepts_a_session(self, project: AuthProject) -> None:
        project.create_db()
        user = project.add_user()
        cookie = project.session_cookie(user)
        project.write_toggle("")

        resp = build_client(project.root).get("/api/probe", headers={"Cookie": cookie})

        assert resp.status_code == 200
        assert resp.json()["user"] == user.email
        assert resp.json()["auth_disabled"] is False

    def test_no_value_requires_sign_in_for_websockets(self, project: AuthProject) -> None:
        router = APIRouter()

        @router.websocket("/ws")
        async def _ws(websocket: WebSocket) -> None:
            await websocket.accept()
            await websocket.send_text("hello")

        project.create_db()
        project.write_toggle("")
        client = build_client(project.root, router)

        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect("/ws", headers={"host": "localhost:8800"}) as ws:
                ws.receive_text()
        assert refused.value.code == 1008

    @pytest.mark.parametrize("text", EXPLICIT_OFF)
    def test_explicit_off_stays_off(self, project: AuthProject, text: str) -> None:
        project.create_db()
        project.write_toggle(text)

        resp = build_client(project.root).get("/api/probe")

        assert resp.status_code == 200
        assert resp.json()["auth_disabled"] is True

    @pytest.mark.parametrize("text", NO_VALUE)
    def test_no_value_without_auth_db_is_unchanged(self, project: AuthProject, text: str) -> None:
        project.write_toggle(text)

        resp = build_client(project.root).get("/api/probe")

        assert resp.status_code == 200
        assert resp.json()["auth_disabled"] is True  # permission-checked routes stay usable

    def test_the_log_names_the_recovery_commands_once(self, project: AuthProject) -> None:
        project.create_db()
        project.write_toggle("")
        client = build_client(project.root)

        with patch("dango.web.middleware.auth.logger") as logger:
            client.get("/api/probe")
            with patch("dango.web.middleware.auth._AUTH_TOGGLE_CACHE_TTL", 0.0):
                client.get("/api/probe")

        calls = [c for c in logger.warning.call_args_list if c.args[0] == "auth_toggle_no_value"]
        assert len(calls) == 1
        assert "dango auth enable" in calls[0].kwargs["detail"]
        assert "dango auth disable" in calls[0].kwargs["detail"]

    def test_a_file_removed_while_running_keeps_sign_in_on(self, project: AuthProject) -> None:
        project.create_db()
        project.write_toggle("enabled: true\n")
        client = build_client(project.root)
        assert client.get("/api/probe").status_code == 401

        project.toggle_path.unlink()
        with patch("dango.web.middleware.auth.logger") as logger:
            with patch("dango.web.middleware.auth._AUTH_TOGGLE_CACHE_TTL", 0.0):
                resp = client.get("/api/probe")

        assert resp.status_code == 401
        calls = [c for c in logger.warning.call_args_list if c.args[0] == "auth_toggle_no_value"]
        assert len(calls) == 1
        assert "missing" in calls[0].kwargs["detail"]

    def test_the_logged_steps_work_for_a_removed_file(self, project: AuthProject) -> None:
        project.create_db()
        project.add_user(email="admin@test.com", role=Role.ADMIN)
        client = build_client(project.root)

        with patch("dango.web.middleware.auth._AUTH_TOGGLE_CACHE_TTL", 0.0):
            assert client.get("/api/probe").status_code == 401
            _cli(project, "enable", answers="admin@test.com\n")
            _cli(project, "disable", answers="y\n")
            assert client.get("/api/probe").status_code == 200

    def test_no_file_and_no_auth_db_is_unchanged(self, project: AuthProject) -> None:
        resp = build_client(project.root).get("/api/probe")

        assert resp.status_code == 200
        assert resp.json()["auth_disabled"] is True


@pytest.mark.unit
class TestCommands:
    def test_status_reports_enabled(self, project: AuthProject) -> None:
        project.create_db()
        project.write_toggle("")

        assert "Authentication: Enabled" in _cli(project, "status")

    def test_disable_turns_sign_in_off(self, project: AuthProject) -> None:
        project.create_db()
        project.write_toggle("")

        _cli(project, "disable", answers="y\n")

        assert is_auth_explicitly_disabled(project.root) is True
        assert build_client(project.root).get("/api/probe").status_code == 200

    def test_enable_records_the_value(self, project: AuthProject) -> None:
        project.create_db()
        project.add_user(email="admin@test.com", role=Role.ADMIN)
        project.write_toggle("")

        _cli(project, "enable", answers="admin@test.com\n")

        assert "enabled: true" in project.toggle_path.read_text(encoding="utf-8")


@pytest.mark.unit
class TestBindDecision:
    @pytest.mark.parametrize("text", ["enabled: ''\n", "enabled: []\n", "enabled: {}\n"])
    def test_a_non_boolean_value_is_not_explicit_off(self, project: AuthProject, text: str) -> None:
        project.write_toggle(text)

        assert is_auth_explicitly_disabled(project.root) is False
        # but with no auth.db sign-in is off all the same, so the bind stays on this computer
        assert resolve_bind_host(project.root, None, default_host="0.0.0.0").host == "127.0.0.1"
