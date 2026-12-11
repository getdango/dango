"""tests/unit/test_invite_link_fragment.py

Invite links carry their token after "#": the token is in no request line an access log writes; older links still work.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from uvicorn.protocols.utils import get_path_with_query_string

from dango.auth import database as db
from dango.auth.security import hash_token
from dango.web.middleware.auth import AuthMiddleware
from tests.unit.test_web_auth_invite import (
    _H,
    _admin_client,
    _make_app,
    _make_db,
    _make_invited_user,
)

pytestmark = pytest.mark.unit

PASSWORD = "Correct-Horse-Battery-9"
# 43 characters = 32 random bytes; the length stops the match where the console writes no colour
# codes (Windows) and the text after the link is joined onto it
_TOKEN_IN_LINK = re.compile(r"/invite/#([A-Za-z0-9_-]{43})")


def _token_of(link: str) -> str:
    """The token of a new-style link; fails when the token is anywhere in the path."""
    path, _, fragment = link.partition("#")
    assert path.endswith("/invite/"), link
    assert fragment, link
    return fragment


def test_admin_created_invite_link_has_the_token_after_the_hash(tmp_path: Path) -> None:
    client, db_path, _ = _admin_client(tmp_path)
    resp = client.post("/api/admin/users", json={"email": "new@example.com"}, headers=_H)
    token = _token_of(resp.json()["invite_url"])
    user = db.get_user_by_email(db_path, "new@example.com")
    assert user is not None and user.invite_token_hash == hash_token(token)


def test_reinvite_link_has_the_token_after_the_hash(tmp_path: Path) -> None:
    client, db_path, _ = _admin_client(tmp_path)
    user, _ = _make_invited_user(db_path)
    resp = client.post(f"/api/admin/users/{user.id}/reinvite", headers=_H)
    token = _token_of(resp.json()["invite_url"])
    updated = db.get_user_by_id(db_path, user.id)
    assert updated is not None and updated.invite_token_hash == hash_token(token)


def test_cli_add_user_prints_a_link_with_the_token_after_the_hash(tmp_path: Path) -> None:
    from dango.cli.main import cli

    db_path = _make_db(tmp_path)
    (tmp_path / ".dango" / "project.yml").write_text("project:\n  name: t\n", encoding="utf-8")
    with patch("dango.cli.utils.find_project_root", return_value=tmp_path):
        result = CliRunner().invoke(cli, ["auth", "add-user", "cli@example.com"])
    assert result.exit_code == 0, result.output
    found = _TOKEN_IN_LINK.search("".join(result.output.split()))
    assert found, result.output
    user = db.get_user_by_email(db_path, "cli@example.com")
    assert user is not None
    assert user.invite_token_hash == hash_token(found.group(1)), result.output


class _AccessLog:
    """Records each request line as uvicorn's access log writes it (path and query string)."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.lines: list[str] = []

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            self.lines.append(f"{scope['method']} {get_path_with_query_string(scope)}")
        await self.app(scope, receive, send)


def _logged_client(db_path: Path) -> tuple[TestClient, _AccessLog]:
    log = _AccessLog(_make_app(db_path))
    return TestClient(log, raise_server_exceptions=False), log


def test_accepting_a_new_link_writes_the_token_to_no_access_log_line(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    user, token = _make_invited_user(db_path)
    client, log = _logged_client(db_path)

    page = client.get(f"/invite/#{token}")  # what the browser requests for the link
    info = client.post("/api/auth/invite-info", json={"token": token}, headers=_H)
    accept = client.post(
        "/api/auth/accept-invite", json={"token": token, "password": PASSWORD}, headers=_H
    )

    assert page.status_code == 200
    assert info.status_code == 200 and info.json() == {"email": user.email}
    assert accept.status_code == 200, accept.text
    assert len(log.lines) == 3
    assert not [line for line in log.lines if token in line], log.lines


def test_an_old_link_still_works(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    user, token = _make_invited_user(db_path)
    client, log = _logged_client(db_path)
    resp = client.get(f"/invite/{token}")
    assert resp.status_code == 200 and user.email in resp.text
    assert token in log.lines[0]  # the recorder sees a token that is in the path


def test_fragment_page_reads_the_token_in_the_browser(tmp_path: Path) -> None:
    client, _ = _logged_client(_make_db(tmp_path))
    resp = client.get("/invite/")
    assert resp.status_code == 200
    assert "window.location.hash" in resp.text and "/api/auth/invite-info" in resp.text


@pytest.mark.parametrize("hours", [-1, None], ids=["expired", "unknown"])
def test_invite_info_refuses_a_token_that_is_not_pending(tmp_path: Path, hours: Any) -> None:
    db_path = _make_db(tmp_path)
    token = "not-a-token"
    if hours is not None:
        _, token = _make_invited_user(db_path, hours_valid=hours)
    client, _ = _logged_client(db_path)
    resp = client.post("/api/auth/invite-info", json={"token": token}, headers=_H)
    assert resp.status_code == 400
    assert "invalid or has expired" in resp.json()["message"]


def test_invite_info_refuses_a_malformed_body(tmp_path: Path) -> None:
    client, _ = _logged_client(_make_db(tmp_path))
    resp = client.post("/api/auth/invite-info", content=b"[1]", headers=_H)
    assert resp.status_code == 400


def test_invite_info_is_reachable_before_login(tmp_path: Path) -> None:
    middleware = AuthMiddleware(app=None, project_root=tmp_path)
    assert middleware._is_public_route("/api/auth/invite-info")
    assert middleware._is_public_route("/invite/")


def test_fragment_page_asks_for_the_invite_once(tmp_path: Path) -> None:
    """Alpine calls ``init()`` on its own; an ``x-init="init()"`` too would post the token twice."""
    client, _ = _logged_client(_make_db(tmp_path))
    text = client.get("/invite/").text
    assert 'x-data="inviteForm()"' in text
    assert 'x-init="init()"' not in text
