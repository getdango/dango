"""tests/unit/test_oauth_expiry_and_disconnect.py

OAuth expiry as stored and read, disconnect results, sign-in outcomes and storage error text.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import toml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import dango.web
from dango.auth.models import Role, User
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.oauth.providers import FacebookOAuthProvider
from dango.oauth.storage import OAuthStorage
from dango.web.routes.oauth_connect import router as connect_router
from dango.web.routes.secrets import router as secrets_router
from tests.factories.oauth_factories import make_facebook_credential

pytestmark = pytest.mark.unit

_CONNECT = "dango.web.routes.oauth_connect"
_LIFETIME = 5_183_944  # seconds, about 60 days
_MARKER = "synthetic0secret0value"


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


def _write(project_root: Path, text: str) -> Path:
    (project_root / ".dlt").mkdir(exist_ok=True)
    path = project_root / ".dlt" / "secrets.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _entry(source_type: str, provider: str, expires_at: str | None) -> dict[str, Any]:
    """One stored connection, in the shape the storage writes."""
    google = source_type.startswith("google_")
    creds = {"client_id": "fake-id", "client_secret": "fake-secret", "refresh_token": "fake-rt"}
    source = {"credentials": creds} if google else {"access_token": "fake-at"}
    meta = {
        "provider": provider,
        "identifier": "someone@example.com",
        "account_info": "Someone",
        "created_at": "2026-01-01T10:00:00",
    }
    if expires_at is not None:
        meta["expires_at"] = expires_at
    return {"sources": {source_type: source}, "dango": {"oauth": {source_type: meta}}}


def _store(project_root: Path, *entries: dict[str, Any]) -> Path:
    data: dict[str, Any] = {"sources": {}, "dango": {"oauth": {}}}
    for entry in entries:
        data["sources"].update(entry["sources"])
        data["dango"]["oauth"].update(entry["dango"]["oauth"])
    return _write(project_root, toml.dumps(data))


def _naive(delta: timedelta) -> str:
    """A timestamp as Dango 1.0.14 wrote it: local time without a timezone."""
    return (datetime.now() + delta).isoformat()


def _callback(
    project_root: Path, source_type: str, tokens: dict[str, Any]
) -> tuple[Any, MagicMock]:
    client = _client(project_root)
    client.cookies.set("dango_source_oauth_state", "test-state")
    client.cookies.set("dango_source_oauth_type", source_type)
    with (
        patch(f"{_CONNECT}._load_cloud_domain", return_value="example.com"),
        patch(f"{_CONNECT}._get_client_credentials", return_value=("fake-id", "fake-secret")),
        patch(f"{_CONNECT}._exchange_code", return_value=tokens),
        patch(f"{_CONNECT}.fetch_google_user_info", return_value={"email": "user@example.com"}),
        patch(f"{_CONNECT}.log_auth_event") as audit,
    ):
        response = client.get(
            f"/oauth/callback/{source_type}?state=test-state&code=fake-code",
            follow_redirects=False,
        )
    return response, audit


def _query(response: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(response.headers["location"]).query)


def _stored_meta(project_root: Path, source_type: str) -> dict[str, Any]:
    data = toml.load(project_root / ".dlt" / "secrets.toml")
    return dict(data["dango"]["oauth"][source_type])


def _assert_sixty_days_in_utc(stored: str) -> None:
    value = datetime.fromisoformat(stored)
    assert value.utcoffset() == timedelta(0)
    remaining = value - datetime.now(tz=timezone.utc)
    assert timedelta(days=59) < remaining <= timedelta(days=60)


def _check_expiry(project_root: Path, source_type: str) -> dict[str, Any] | None:
    runner: Any = SimpleNamespace(project_root=project_root)
    return DltPipelineRunner._check_oauth_token_expiry(runner, source_type, source_type)


def _facebook_provider(project_root: Path) -> FacebookOAuthProvider:
    manager: Any = SimpleNamespace(project_root=project_root)
    return FacebookOAuthProvider(manager)


# ---------------------------------------------------------------------------
# What the web sign-in stores
# ---------------------------------------------------------------------------


def test_google_sign_in_stores_no_expiry(tmp_path: Path) -> None:
    tokens = {"access_token": "fake-at", "refresh_token": "fake-rt", "expires_in": 3599}

    response, _ = _callback(tmp_path, "google_ads", tokens)

    assert _query(response) == {"connected": ["google_ads"]}
    assert "expires_at" not in _stored_meta(tmp_path, "google_ads")
    cred = OAuthStorage(tmp_path).get("google_ads")
    assert cred is not None
    assert (cred.is_expired(), cred.days_until_expiry()) == (False, None)


def test_facebook_sign_in_stores_the_token_expiry_in_utc(tmp_path: Path) -> None:
    tokens = {"access_token": "fake-at", "expires_in": _LIFETIME}

    response, _ = _callback(tmp_path, "facebook_ads", tokens)

    assert _query(response) == {"connected": ["facebook_ads"]}
    _assert_sixty_days_in_utc(_stored_meta(tmp_path, "facebook_ads")["expires_at"])


def test_facebook_command_line_sign_in_stores_utc_expiry(tmp_path: Path) -> None:
    answers = ["fake-short-token", "fake-app-id", "fake-app-secret", "123456"]
    provider = _facebook_provider(tmp_path)
    with (
        patch("dango.oauth.providers.Prompt.ask", side_effect=answers),
        patch("dango.oauth.providers.Confirm.ask", return_value=True),
        patch.object(provider, "_exchange_token", return_value="fake-long-token"),
    ):
        assert provider.authenticate() == "facebook_ads"

    _assert_sixty_days_in_utc(_stored_meta(tmp_path, "facebook_ads")["expires_at"])


def test_facebook_token_extension_stores_utc_expiry(tmp_path: Path) -> None:
    provider = _facebook_provider(tmp_path)
    existing = make_facebook_credential(
        provider="facebook_ads",
        expires_at=datetime.now(tz=timezone.utc) + timedelta(days=3),
        metadata={"app_id": "fake-app-id", "app_secret": "fake-app-secret"},
    )
    assert OAuthStorage(tmp_path).save(existing)
    with (
        patch("dango.oauth.providers.Confirm.ask", return_value=True),
        patch.object(provider, "_exchange_token", return_value="fake-new-token"),
    ):
        assert provider.authenticate() == "facebook_ads"

    _assert_sixty_days_in_utc(_stored_meta(tmp_path, "facebook_ads")["expires_at"])


# ---------------------------------------------------------------------------
# Connections already stored by 1.0.14
# ---------------------------------------------------------------------------


def test_stored_google_access_token_lifetime_is_ignored(tmp_path: Path) -> None:
    _store(tmp_path, _entry("google_ads", "google", _naive(timedelta(days=-30))))
    storage = OAuthStorage(tmp_path)

    for cred in [storage.get("google_ads"), *storage.list()]:
        assert cred is not None
        assert cred.expires_at is None
        assert (cred.is_expired(), cred.is_expiring_soon()) == (False, False)
    assert _check_expiry(tmp_path, "google_ads") is None


@pytest.fixture
def five_hours_ahead(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run in a zone that is not UTC where the platform allows switching it."""
    tzset = getattr(time, "tzset", lambda: None)
    monkeypatch.setenv("TZ", "Etc/GMT-5")
    tzset()
    yield
    monkeypatch.undo()
    tzset()


@pytest.mark.parametrize("provider", ["facebook", "facebook_ads"])
def test_stored_naive_facebook_expiry_is_read_as_local_time(
    tmp_path: Path, provider: str, five_hours_ahead: None
) -> None:
    stored = _naive(timedelta(days=30))
    _store(tmp_path, _entry("facebook_ads", provider, stored))
    storage = OAuthStorage(tmp_path)

    for cred in [storage.get("facebook_ads"), *storage.list()]:
        assert cred is not None and cred.expires_at is not None
        assert cred.expires_at == datetime.fromisoformat(stored).astimezone(timezone.utc)
        assert cred.expires_at.utcoffset() == timedelta(0)
        assert cred.is_expired() is False
        assert cred.days_until_expiry() in (29, 30)
    assert _check_expiry(tmp_path, "facebook_ads") is None


def test_stored_aware_expiry_keeps_its_instant(tmp_path: Path) -> None:
    stored = "2030-03-01T12:00:00+02:00"
    _store(tmp_path, _entry("facebook_ads", "facebook", stored))

    cred = OAuthStorage(tmp_path).get("facebook_ads")

    assert cred is not None
    assert cred.expires_at == datetime(2030, 3, 1, 10, 0, tzinfo=timezone.utc)


def test_expired_stored_facebook_token_still_blocks_a_sync(tmp_path: Path) -> None:
    _store(tmp_path, _entry("facebook_ads", "facebook", _naive(timedelta(days=-2))))

    with pytest.raises(ValueError, match="OAuth credentials expired"):
        _check_expiry(tmp_path, "facebook_ads")


def test_connection_list_includes_every_stored_connection(tmp_path: Path) -> None:
    _store(
        tmp_path,
        _entry("google_ads", "google", _naive(timedelta(hours=-1))),
        _entry("facebook_ads", "facebook", _naive(timedelta(days=30))),
        _entry("google_sheets", "google", None),
    )
    ok = MagicMock(status_code=200)
    ok.json.return_value = {"access_token": "fake-at", "email": "someone@example.com"}

    with (
        patch("dango.oauth.validation.requests.post", return_value=ok),
        patch("dango.oauth.validation.requests.get", return_value=ok),
    ):
        items = _client(tmp_path).get("/api/secrets/oauth").json()

    by_source = {item["source_type"]: item for item in items}
    assert set(by_source) == {"google_ads", "facebook_ads", "google_sheets"}
    assert [item["valid"] for item in items] == [True, True, True]
    assert by_source["google_ads"]["expires_at"] is None
    assert by_source["google_ads"]["is_expired"] is False
    assert by_source["facebook_ads"]["expires_at"].endswith("+00:00")


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


def test_failed_disconnect_is_reported_and_not_audited(tmp_path: Path) -> None:
    path = _store(tmp_path, _entry("google_ads", "google", None))
    before = path.read_text(encoding="utf-8")

    with (
        patch("dango.oauth.storage.write_private_text", side_effect=PermissionError("no")),
        patch("dango.web.routes.secrets.log_auth_event") as audit,
    ):
        response = _client(tmp_path).delete("/api/secrets/oauth/google_ads")

    assert response.status_code == 500
    assert response.json() == {"message": "Failed to disconnect OAuth credentials."}
    audit.assert_not_called()
    assert path.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# Google sign-in without a refresh token
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [{}, {"refresh_token": ""}])
def test_google_sign_in_without_refresh_token_saves_nothing(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    path = _store(tmp_path, _entry("google_ads", "google", None))
    before = path.read_text(encoding="utf-8")

    response, audit = _callback(tmp_path, "google_ads", {"access_token": "fake-at", **extra})

    assert _query(response) == {"error": ["no_refresh_token"]}
    audit.assert_not_called()
    assert path.read_text(encoding="utf-8") == before


def test_secrets_page_has_a_message_for_every_sign_in_error() -> None:
    package = Path(dango.web.__file__).parent
    route = (package / "routes" / "oauth_connect.py").read_text(encoding="utf-8")
    template = (package / "templates" / "secrets.html").read_text(encoding="utf-8")
    message_map = re.search(r"connectErrorMessage:\s*\{(.*?)\}\[", template, re.DOTALL)
    assert message_map is not None

    emitted = set(re.findall(r"\?error=([a-z_]+)", route))

    assert "no_refresh_token" in emitted
    assert emitted - set(re.findall(r"'([a-z_]+)':", message_map.group(1))) == set()


# ---------------------------------------------------------------------------
# Storage error text
# ---------------------------------------------------------------------------

# Each of these makes the TOML parser quote file content in its exception message.
_UNPARSABLE = {
    "bad_value": f"[sources.a]\napi_key = 12{_MARKER}\n",
    "repeated_table": f'[sources.a]\napi_key = "{_MARKER}"\n[sources]\n[sources]\n',
}


def _output(capsys: pytest.CaptureFixture[str]) -> str:
    return capsys.readouterr().out.replace("\n", "")


@pytest.mark.parametrize("content", _UNPARSABLE.values(), ids=_UNPARSABLE.keys())
@pytest.mark.parametrize("operation", ["save", "get", "list", "delete"])
def test_unparsable_secrets_file_is_not_quoted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str, operation: str
) -> None:
    with pytest.raises(toml.TomlDecodeError) as raised:
        toml.loads(content)
    assert _MARKER in str(raised.value)
    _write(tmp_path, content)
    storage = OAuthStorage(tmp_path)
    arguments: dict[str, list[Any]] = {
        "save": [make_facebook_credential()],
        "get": ["facebook_ads"],
        "list": [],
        "delete": ["facebook_ads"],
    }

    getattr(storage, operation)(*arguments[operation])

    output = _output(capsys)
    assert _MARKER not in output
    assert f"not valid TOML (line {raised.value.lineno}," in output


@pytest.mark.parametrize("operation", ["get", "list"])
def test_bad_stored_date_is_not_quoted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    _store(tmp_path, _entry("facebook_ads", "facebook", _MARKER))
    storage = OAuthStorage(tmp_path)

    result = storage.get("facebook_ads") if operation == "get" else storage.list()

    assert not result
    output = _output(capsys)
    assert _MARKER not in output
    assert "facebook_ads: ValueError" in output


def test_write_failure_names_the_reason(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tmp_path, "")
    error = PermissionError(13, "Permission denied")

    with patch("dango.oauth.storage.write_private_text", side_effect=error):
        assert OAuthStorage(tmp_path).save(make_facebook_credential()) is False

    assert "PermissionError: Permission denied" in _output(capsys)
