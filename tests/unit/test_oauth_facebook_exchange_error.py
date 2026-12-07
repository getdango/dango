"""tests/unit/test_oauth_facebook_exchange_error.py

A failed Facebook token exchange prints the status code and Facebook's message, never the app secret or token in the request URL.
"""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import requests
from rich.console import Console

from dango.oauth.providers import FacebookOAuthProvider

pytestmark = pytest.mark.unit

APP_SECRET = "APPSECRETCANARY0123"
SHORT_TOKEN = "SHORTTOKENCANARY4567"
FB_MESSAGE = "Error validating client secret."


def _response(*args: Any, params: dict[str, str] | None = None, **kwargs: Any) -> Any:
    """A real 400 response for the request the provider makes (its URL holds the query values)."""
    prepared = requests.Request("GET", args[0], params=params).prepare()
    response = requests.Response()
    response.status_code = 400
    response.reason = "Bad Request"
    response.url = str(prepared.url)
    response.request = prepared
    response._content = json.dumps({"error": {"message": FB_MESSAGE, "code": 1}}).encode()
    return response


def _exchange(tmp_path: Path, **get: Any) -> str:
    manager: Any = SimpleNamespace(project_root=tmp_path)
    provider = FacebookOAuthProvider(manager)
    printed = StringIO()
    with (
        patch("dango.oauth.providers.requests.get", **get),
        patch("dango.oauth.providers.console", Console(file=printed, width=500)),
    ):
        assert provider._exchange_token(SHORT_TOKEN, "1234", APP_SECRET) is None
    return printed.getvalue()


def test_http_error_prints_status_and_facebooks_message_only(tmp_path: Path) -> None:
    printed = _exchange(tmp_path, side_effect=_response)
    assert APP_SECRET not in printed and SHORT_TOKEN not in printed
    assert "400" in printed and FB_MESSAGE in printed
    assert "graph.facebook.com" not in printed


def test_connection_error_prints_no_url(tmp_path: Path) -> None:
    url = f"/v18.0/oauth/access_token?client_secret={APP_SECRET}&fb_exchange_token={SHORT_TOKEN}"
    error = requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")
    printed = _exchange(tmp_path, side_effect=error)
    assert APP_SECRET not in printed and SHORT_TOKEN not in printed
    assert "ConnectionError" in printed
