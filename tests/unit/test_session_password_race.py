"""tests/unit/test_session_password_race.py

A password reset that lands between a sign-in's password check and the session insert wins: the
sign-in gets no session (401) instead of a session that the reset never ended.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pyotp
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from dango.auth import database as db
from dango.auth import sessions
from dango.auth.models import Role, User
from dango.auth.password_reset import reset_user_password
from dango.auth.security import hash_password
from dango.auth.totp import enable_totp, generate_totp_secret, setup_totp
from dango.exceptions import DangoError
from dango.migrations.runner import MigrationRunner
from dango.web.middleware.auth import COOKIE_NAME
from dango.web.routes.auth import router as auth_router
from dango.web.routes.auth_2fa import router as auth_2fa_router

pytestmark = pytest.mark.unit

_PASSWORD = "securepassword123"
_MIGRATIONS = Path(__file__).resolve().parents[2] / "dango" / "migrations" / "auth"
_HDRS = {"X-Requested-With": "XMLHttpRequest"}


def _make_db(tmp_path: Path) -> Path:
    (tmp_path / ".dango").mkdir()
    db_path = tmp_path / ".dango" / "auth.db"
    MigrationRunner(db_path=db_path, db_name="auth", migrations_dir=_MIGRATIONS).apply_pending()
    return db_path


def _make_user(db_path: Path, **overrides: Any) -> User:
    fields: dict[str, Any] = {
        "email": "test@example.com",
        "password_hash": hash_password(_PASSWORD),
        "role": Role.EDITOR,
    }
    fields.update(overrides)
    user = User(**fields)
    db.create_user(db_path, user)
    return user


def _make_app(db_path: Path, user: User | None = None) -> TestClient:
    from dango.web.app import dango_error_handler

    app = FastAPI()
    app.state.project_root = db_path.parent.parent
    app.include_router(auth_router)
    app.include_router(auth_2fa_router)
    app.add_exception_handler(DangoError, dango_error_handler)  # as create_app() does
    if user is not None:

        @app.middleware("http")
        async def _set(request: Any, call_next: Any) -> Any:
            request.state.user = db.get_user_by_id(db_path, user.id)
            request.state.auth_method = "session"
            return await call_next(request)

    return TestClient(app, raise_server_exceptions=False)


def _active_sessions(db_path: Path, user_id: str) -> int:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE user_id = ? AND is_active = 1", (user_id,)
        ).fetchone()
    return int(row[0])


@pytest.fixture
def reset_before_insert(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Path, str], None]]:
    """Arm an admin reset that commits just before the next session is inserted."""
    armed: list[tuple[Path, str]] = []
    real = sessions.security.generate_session_token

    def token() -> str:
        # create_session makes the token after the caller's password check, before the insert
        while armed:
            db_path, user_id = armed.pop()
            reset_user_password(db_path, user_id, hash_password("admin-set-Password-91"))
        return real()

    monkeypatch.setattr(sessions.security, "generate_session_token", token)
    yield lambda db_path, user_id: armed.append((db_path, user_id))


def test_password_login_loses_to_a_reset(tmp_path: Path, reset_before_insert: Any) -> None:
    db_path = _make_db(tmp_path)
    user = _make_user(db_path)
    client = _make_app(db_path)

    reset_before_insert(db_path, user.id)
    resp = client.post("/api/auth/login", json={"email": user.email, "password": _PASSWORD})

    assert resp.status_code == 401
    assert COOKIE_NAME not in resp.cookies
    assert _active_sessions(db_path, user.id) == 0


def test_partial_2fa_login_loses_to_a_reset(tmp_path: Path, reset_before_insert: Any) -> None:
    db_path = _make_db(tmp_path)
    user = _make_user(db_path)
    secret = generate_totp_secret()
    setup_totp(db_path, user.id, secret, ["AAAA-BBBB"])
    enable_totp(db_path, user.id)
    client = _make_app(db_path)

    reset_before_insert(db_path, user.id)
    resp = client.post("/api/auth/login", json={"email": user.email, "password": _PASSWORD})

    assert resp.status_code == 401
    assert COOKIE_NAME not in resp.cookies
    assert _active_sessions(db_path, user.id) == 0


def test_2fa_verify_loses_to_a_reset(tmp_path: Path, reset_before_insert: Any) -> None:
    db_path = _make_db(tmp_path)
    user = _make_user(db_path)
    secret = generate_totp_secret()
    setup_totp(db_path, user.id, secret, ["AAAA-BBBB"])
    enable_totp(db_path, user.id)
    client = _make_app(db_path)
    resp = client.post("/api/auth/login", json={"email": user.email, "password": _PASSWORD})
    assert resp.status_code == 200 and resp.json()["requires_2fa"] is True
    cookie = resp.cookies.get(COOKIE_NAME)

    reset_before_insert(db_path, user.id)
    resp = client.post(
        "/api/auth/2fa/verify",
        json={"code": pyotp.TOTP(secret).now(), "is_recovery": False},
        cookies={COOKIE_NAME: cookie},
        headers=_HDRS,
    )

    assert resp.status_code == 401
    assert resp.cookies.get(COOKIE_NAME) is None
    assert _active_sessions(db_path, user.id) == 0


def test_change_password_session_loses_to_an_admin_reset(
    tmp_path: Path, reset_before_insert: Any
) -> None:
    db_path = _make_db(tmp_path)
    user = _make_user(db_path)
    client = _make_app(db_path, user)

    reset_before_insert(db_path, user.id)
    resp = client.post(
        "/api/auth/change-password",
        json={"current_password": _PASSWORD, "new_password": "A-new-Passphrase-2026"},
        headers=_HDRS,
    )

    assert resp.status_code == 401
    assert _active_sessions(db_path, user.id) == 0


def test_sign_in_without_a_reset_still_works(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    user = _make_user(db_path)
    client = _make_app(db_path)

    resp = client.post("/api/auth/login", json={"email": user.email, "password": _PASSWORD})

    assert resp.status_code == 200
    assert COOKIE_NAME in resp.cookies
    assert _active_sessions(db_path, user.id) == 1


def test_create_session_checks_the_hash(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path)
    user = _make_user(db_path)
    assert user.password_hash is not None

    sessions.create_session(db_path, user.id, password_hash=user.password_hash)
    with pytest.raises(DangoError):
        sessions.create_session(db_path, user.id, password_hash=hash_password("other-Pass-77"))
    sessions.create_session(db_path, user.id)  # no hash given: OAuth sign-ins, unchanged

    assert _active_sessions(db_path, user.id) == 2
