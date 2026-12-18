"""tests/unit/test_oauth_error_content.py

What credential errors and their log lines carry, and a Facebook sign-in without a token.
"""

from __future__ import annotations

import traceback
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dango.auth.models import Role, User
from dango.config.credentials import CredentialManager
from dango.exceptions import ConfigError
from dango.oauth.web_flow import OAuthFlowError, exchange_facebook_code
from dango.web.routes.oauth_connect import router as connect_router
from dango.web.routes.secrets import router as secrets_router

pytestmark = pytest.mark.unit

_MARKER = "synthetic0secret0value"

# Each of these makes the TOML parser quote file content in its exception message.
_UNPARSABLE = {
    "bad_value": f"[sources.a]\napi_key = 12{_MARKER}\n",
    "repeated_table": f'[sources.a]\napi_key = "{_MARKER}"\n[sources]\n[sources]\n',
}


def _write(project_root: Path, name: str, text: str) -> Path:
    (project_root / ".dlt").mkdir(exist_ok=True)
    path = project_root / ".dlt" / name
    path.write_text(text, encoding="utf-8")
    return path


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

    app.include_router(connect_router)
    app.include_router(secrets_router)
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# ConfigError for an unparsable .dlt file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", _UNPARSABLE.values(), ids=_UNPARSABLE.keys())
@pytest.mark.parametrize("name", ["secrets.toml", "config.toml"])
def test_config_error_gives_the_position_without_file_content(
    tmp_path: Path, name: str, content: str
) -> None:
    path = _write(tmp_path, name, content)
    manager = CredentialManager(tmp_path)
    load = manager.load_secrets if name == "secrets.toml" else manager.load_config

    with pytest.raises(ConfigError, match="not valid TOML") as raised:
        load()

    error = raised.value
    printed = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    for text in (str(error), repr(error), error.user_message, printed):
        assert _MARKER not in text
    line = content.count("\n")  # both faults are on the last line
    assert f"line {line}, column " in str(error)
    assert f"line {line}, column " in error.user_message
    assert path.read_text(encoding="utf-8") == content


# ---------------------------------------------------------------------------
# Log lines of the Secrets routes
# ---------------------------------------------------------------------------


def _assert_logged_without_content(logger: MagicMock, event: str, error_type: str) -> None:
    logger.warning.assert_called_once()
    call = logger.warning.call_args
    assert call.args == (event,)
    assert call.kwargs["error_type"] == error_type
    assert "exc_info" not in call.kwargs
    assert _MARKER not in str(logger.mock_calls)


@pytest.mark.parametrize("content", _UNPARSABLE.values(), ids=_UNPARSABLE.keys())
def test_disconnect_with_an_unparsable_file_logs_only_the_error_type(
    tmp_path: Path, content: str
) -> None:
    _write(tmp_path, "secrets.toml", content)

    with patch("dango.web.routes.secrets.logger") as logger:
        response = _client(tmp_path).delete("/api/secrets/oauth/facebook_ads")

    assert response.status_code == 500
    assert _MARKER not in response.text
    _assert_logged_without_content(logger, "secrets_oauth_disconnect_failed", "TomlDecodeError")
    assert logger.warning.call_args.kwargs["source_type"] == "facebook_ads"


@pytest.mark.parametrize("url", ["/api/secrets", "/api/secrets/oauth"])
def test_list_failure_logs_only_the_error_type(tmp_path: Path, url: str) -> None:
    _write(tmp_path, "secrets.toml", "")

    with (
        patch("dango.oauth.storage.OAuthStorage.list", side_effect=RuntimeError(_MARKER)),
        patch("dango.web.routes.secrets.logger") as logger,
    ):
        response = _client(tmp_path).get(url)

    assert response.status_code == 200
    _assert_logged_without_content(logger, "secrets_oauth_list_failed", "RuntimeError")


# ---------------------------------------------------------------------------
# Facebook sign-in without an access token
# ---------------------------------------------------------------------------


def _facebook_responses(long_lived: dict[str, Any]) -> list[MagicMock]:
    responses = []
    for body in ({"access_token": "fake-short-token"}, long_lived):
        response = MagicMock(status_code=200)
        response.json.return_value = body
        responses.append(response)
    return responses


_NO_TOKEN = [{}, {"access_token": ""}]


@pytest.mark.parametrize("long_lived", _NO_TOKEN)
def test_facebook_exchange_without_an_access_token_raises(long_lived: dict[str, Any]) -> None:
    with (
        patch("dango.oauth.web_flow.requests.get", side_effect=_facebook_responses(long_lived)),
        pytest.raises(OAuthFlowError, match="access token"),
    ):
        exchange_facebook_code("code", "fake-id", "fake-secret", "https://example.com/cb")


@pytest.mark.parametrize("long_lived", _NO_TOKEN)
def test_facebook_sign_in_without_an_access_token_is_not_connected(
    tmp_path: Path, long_lived: dict[str, Any]
) -> None:
    before = '[sources.facebook_ads]\naccess_token = "fake-previous-token"\n'
    path = _write(tmp_path, "secrets.toml", before)
    client = _client(tmp_path)
    client.cookies.set("dango_source_oauth_state", "test-state")
    client.cookies.set("dango_source_oauth_type", "facebook_ads")

    with (
        patch("dango.web.routes.oauth_connect._load_cloud_domain", return_value="example.com"),
        patch(
            "dango.web.routes.oauth_connect._get_client_credentials",
            return_value=("fake-id", "fake-secret"),
        ),
        patch("dango.oauth.web_flow.requests.get", side_effect=_facebook_responses(long_lived)),
        patch("dango.web.routes.oauth_connect.log_auth_event") as audit,
    ):
        response = client.get(
            "/oauth/callback/facebook_ads?state=test-state&code=fake-code",
            follow_redirects=False,
        )

    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query == {"error": ["token_exchange_failed"]}
    audit.assert_not_called()
    assert path.read_text(encoding="utf-8") == before
