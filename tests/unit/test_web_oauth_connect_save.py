"""tests/unit/test_web_oauth_connect_save.py

The web OAuth callback reports a connection only when the credentials were actually saved.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import dango.web
from dango.auth.models import Role, User
from dango.web.routes.oauth_connect import router

pytestmark = pytest.mark.unit

_ROUTE = "dango.web.routes.oauth_connect"
_SECRET_VALUES = (
    "fake-client-secret",
    "fake-refresh-token",
    "fake-access-token",
    "fake-auth-code",
)
_PREVIOUS = '[sources.other]\napi_key = "kept"\n'
_UNREADABLE = "[sources.other\n"


def _client(project_root: Path) -> TestClient:
    app = FastAPI()
    app.state.project_root = project_root
    admin = User(
        id="u-admin-1",
        email="admin@test.com",
        password_hash="hashed",
        role=Role.ADMIN,
        is_active=True,
    )

    @app.middleware("http")
    async def set_user(request: Any, call_next: Any) -> Any:
        request.state.user = admin
        request.state.auth_method = "session"
        return await call_next(request)

    app.include_router(router)
    return TestClient(app, raise_server_exceptions=False)


def _secrets_file(project_root: Path, text: str) -> Path:
    (project_root / ".dlt").mkdir()
    path = project_root / ".dlt" / "secrets.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _callback(project_root: Path, source_type: str) -> tuple[Any, MagicMock, MagicMock]:
    """Run the callback with the provider mocked and the real credential storage."""
    client = _client(project_root)
    client.cookies.set("dango_source_oauth_state", "test-state")
    client.cookies.set("dango_source_oauth_type", source_type)
    tokens = {"access_token": "fake-access-token", "refresh_token": "fake-refresh-token"}
    with (
        patch(f"{_ROUTE}._load_cloud_domain", return_value="example.com"),
        patch(
            f"{_ROUTE}._get_client_credentials",
            return_value=("fake-client-id", "fake-client-secret"),
        ),
        patch(f"{_ROUTE}._exchange_code", return_value=tokens),
        patch(f"{_ROUTE}.fetch_google_user_info", return_value={"email": "user@example.com"}),
        patch(f"{_ROUTE}.log_auth_event") as audit,
        patch(f"{_ROUTE}.logger") as logger,
    ):
        response = client.get(
            f"/oauth/callback/{source_type}?state=test-state&code=fake-auth-code",
            follow_redirects=False,
        )
    return response, audit, logger


def _query(response: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(response.headers["location"]).query)


def _assert_reported_as_not_saved(response: Any, audit: MagicMock, logger: MagicMock) -> None:
    assert _query(response) == {"error": ["save_failed"]}
    audit.assert_not_called()
    logger.error.assert_called_once()
    assert logger.error.call_args.args == ("oauth_credential_save_failed",)
    reported = f"{response.headers}{response.text}{logger.mock_calls}"
    for value in _SECRET_VALUES:
        assert value not in reported


@pytest.mark.parametrize("source_type", ["google_ads", "facebook_ads"])
def test_unreadable_secrets_file_is_not_reported_as_connected(
    tmp_path: Path, source_type: str
) -> None:
    secrets_file = _secrets_file(tmp_path, _UNREADABLE)

    response, audit, logger = _callback(tmp_path, source_type)

    _assert_reported_as_not_saved(response, audit, logger)
    assert secrets_file.read_text(encoding="utf-8") == _UNREADABLE


@pytest.mark.parametrize("source_type", ["google_ads", "facebook_ads"])
def test_failed_write_is_not_reported_as_connected(tmp_path: Path, source_type: str) -> None:
    secrets_file = _secrets_file(tmp_path, _PREVIOUS)

    with patch(
        "dango.oauth.storage.write_private_text", side_effect=PermissionError("read-only")
    ) as write:
        response, audit, logger = _callback(tmp_path, source_type)

    write.assert_called_once()
    _assert_reported_as_not_saved(response, audit, logger)
    assert secrets_file.read_text(encoding="utf-8") == _PREVIOUS


@pytest.mark.parametrize("source_type", ["google_ads", "facebook_ads"])
def test_saved_credentials_are_reported_as_connected(tmp_path: Path, source_type: str) -> None:
    secrets_file = _secrets_file(tmp_path, _PREVIOUS)

    response, audit, logger = _callback(tmp_path, source_type)

    assert _query(response) == {"connected": [source_type]}
    audit.assert_called_once()
    logger.error.assert_not_called()
    assert "fake-client-secret" in secrets_file.read_text(encoding="utf-8")


def test_secrets_page_explains_a_failed_save() -> None:
    template = Path(dango.web.__file__).parent / "templates" / "secrets.html"
    message_map = re.search(
        r"connectErrorMessage:\s*\{(.*?)\}\[", template.read_text(encoding="utf-8"), re.DOTALL
    )

    assert message_map is not None
    message = re.search(r"'save_failed':\s*'([^']+)'", message_map.group(1))
    assert message is not None
    assert "could not be saved" in message.group(1)
