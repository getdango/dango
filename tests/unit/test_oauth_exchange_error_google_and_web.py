"""tests/unit/test_oauth_exchange_error_google_and_web.py

A failed Google CLI exchange or web OAuth exchange shows the status and the provider's error only, never secrets.
"""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import quote, quote_plus

import pytest
import requests
from rich.console import Console

from dango.oauth import web_flow
from dango.oauth.exchange_error import response_error_text
from dango.oauth.providers import GoogleOAuthProvider
from dango.oauth.web_flow import OAuthFlowError

pytestmark = pytest.mark.unit

CLIENT_SECRET = "CLIENTSECRETCANARY0123"
AUTH_CODE = "AUTHCODECANARY4567"
SHORT_TOKEN = "SHORTTOKENCANARY8901"
EXTRA = "EXTRAFIELDCANARY2345"
CANARIES = (CLIENT_SECRET, AUTH_CODE, SHORT_TOKEN, EXTRA)


def _clean(text: str) -> None:
    for canary in CANARIES:
        assert canary not in text


def _response(status: int, body: dict[str, Any]) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.reason = "Bad Request"
    response.url = "https://oauth2.googleapis.com/token"
    response._content = json.dumps(body).encode()
    return response


def _google_body() -> dict[str, Any]:
    """Google's error shape; the description echoes the secret and an extra field holds the code."""
    return {
        "error": "invalid_client",
        "error_description": f"Unauthorized client {CLIENT_SECRET}",
        "debug": f"{AUTH_CODE} {EXTRA}",
    }


def _facebook_body() -> dict[str, Any]:
    return {
        "error": {"message": f"Bad secret {CLIENT_SECRET}", "code": 1},
        "debug": f"{SHORT_TOKEN} {EXTRA}",
    }


def _connection_error() -> requests.ConnectionError:
    url = f"/token?code={AUTH_CODE}&client_secret={CLIENT_SECRET}&fb_exchange_token={SHORT_TOKEN}"
    return requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")


# --- Google CLI exchange (dango oauth google) ------------------------------------------------


def _google_cli(tmp_path: Path, post: Any) -> str:
    manager: Any = SimpleNamespace(project_root=tmp_path, callback_url="http://localhost:8080/cb")
    provider = GoogleOAuthProvider(manager)
    printed = StringIO()
    with (
        patch("dango.oauth.providers.requests.post", post),
        patch("dango.oauth.providers.console", Console(file=printed, width=500)),
    ):
        assert provider._exchange_code_for_tokens(AUTH_CODE, "client-id", CLIENT_SECRET) is None
    return printed.getvalue()


def test_google_cli_http_error_prints_status_and_googles_error_only(tmp_path: Path) -> None:
    def post(*args: Any, **kwargs: Any) -> requests.Response:
        return _response(400, _google_body())

    printed = _google_cli(tmp_path, post)
    _clean(printed)
    assert "400" in printed and "invalid_client" in printed and "Unauthorized client" in printed


def test_google_cli_connection_error_prints_the_error_type_only(tmp_path: Path) -> None:
    printed = _google_cli(tmp_path, MagicMock(side_effect=_connection_error()))
    _clean(printed)
    assert "ConnectionError" in printed


# --- Web OAuth flow (Secrets page connect) -------------------------------------------------------


def test_web_google_connection_error_message_has_no_url() -> None:
    with (
        patch("dango.oauth.web_flow.requests.post", side_effect=_connection_error()),
        pytest.raises(OAuthFlowError, match="Failed to contact Google token endpoint") as raised,
    ):
        web_flow.exchange_google_code(AUTH_CODE, "client-id", CLIENT_SECRET, "https://x/cb")
    _clean(str(raised.value))
    assert "ConnectionError" in str(raised.value)


@pytest.mark.parametrize("failing_call", [0, 1])
def test_web_facebook_connection_error_message_has_no_url(failing_call: int) -> None:
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"access_token": SHORT_TOKEN}
    effects: list[Any] = [ok, _connection_error()] if failing_call else [_connection_error()]
    with (
        patch("dango.oauth.web_flow.requests.get", side_effect=effects),
        pytest.raises(OAuthFlowError) as raised,
    ):
        web_flow.exchange_facebook_code(AUTH_CODE, "client-id", CLIENT_SECRET, "https://x/cb")
    _clean(str(raised.value))
    assert "ConnectionError" in str(raised.value)


def test_web_google_failure_log_holds_status_and_error_only() -> None:
    with (
        patch("dango.oauth.web_flow.requests.post", return_value=_response(400, _google_body())),
        patch("dango.oauth.web_flow.logger") as logger,
        pytest.raises(OAuthFlowError, match="Google token exchange failed"),
    ):
        web_flow.exchange_google_code(AUTH_CODE, "client-id", CLIENT_SECRET, "https://x/cb")
    logged = str(logger.mock_calls)
    _clean(logged)
    assert "400" in logged and "invalid_client" in logged


@pytest.mark.parametrize("failing_call", [0, 1])
def test_web_facebook_failure_log_holds_status_and_error_only(failing_call: int) -> None:
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"access_token": SHORT_TOKEN}
    bad = _response(400, _facebook_body())
    effects: list[Any] = [ok, bad] if failing_call else [bad]
    with (
        patch("dango.oauth.web_flow.requests.get", side_effect=effects),
        patch("dango.oauth.web_flow.logger") as logger,
        pytest.raises(OAuthFlowError),
    ):
        web_flow.exchange_facebook_code(AUTH_CODE, "client-id", CLIENT_SECRET, "https://x/cb")
    logged = str(logger.mock_calls)
    _clean(logged)
    assert "400" in logged and "Bad secret" in logged


ODD_SECRET = "APPSEC+R/ET=1x"


@pytest.mark.parametrize(
    "echo",
    [
        ODD_SECRET,
        quote(ODD_SECRET, safe=""),
        quote_plus(ODD_SECRET),
        ODD_SECRET.lower(),
        ODD_SECRET.upper(),
        quote(ODD_SECRET, safe="").lower(),
    ],
    ids=["plain", "quote", "quote-plus", "lower", "upper", "quote-lower"],
)
def test_an_echoed_secret_is_masked_in_any_encoding_or_case(echo: str) -> None:
    text = response_error_text(
        _response(401, {"error": {"message": f"Bad secret {echo} here"}}), secrets=[ODD_SECRET]
    )
    assert echo not in text and "APPSEC" not in text.upper()
    assert text.startswith("HTTP 401: Bad secret") and text.endswith("here")


def test_google_cli_unreadable_200_reply_says_so(tmp_path: Path) -> None:
    def post(*args: Any, **kwargs: Any) -> requests.Response:
        response = _response(200, {})
        response._content = b"<html>not json</html>"
        return response

    printed = _google_cli(tmp_path, post)
    assert "could not reach" not in printed
    assert "unreadable reply from Google" in printed


def test_a_long_message_is_cut_after_the_secret_is_masked() -> None:
    """The secret sits across the 300-character cut: cutting first would leave part of it."""
    secret = "QZSECRETCANARY99"
    message = "x" * 290 + secret + "y" * 400
    text = response_error_text(_response(401, {"error": {"message": message}}), secrets=[secret])
    shown = text.removeprefix("HTTP 401: ")
    assert secret[:6] not in text
    assert len(shown) <= 300 and shown.endswith("...")
