"""tests/unit/test_auth_reset_password_atomic.py

A password reset (CLI and admin web) changes the password, ends the user's sessions and revokes
their API keys together, or changes nothing, and never shows the temporary password when it failed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.auth import database as db
from dango.auth.models import User
from dango.auth.sessions import create_api_key, create_session, validate_api_key, validate_session
from dango.cli.main import cli
from tests.unit.test_cli_auth import _add_user, _setup_project
from tests.unit.test_web_users import _auth_headers, _make_user, _setup_admin_client

_TEMP = "Sentinel-Temp-Password-4471"


def _fail_updates_on(db_path: Path, table: str) -> None:
    """Make every UPDATE of ``table`` fail inside SQLite (a locked or full database)."""
    triggers = {
        "sessions": "CREATE TRIGGER fail_sessions BEFORE UPDATE ON sessions "
        "BEGIN SELECT RAISE(ABORT, 'injected write failure'); END",
        "api_keys": "CREATE TRIGGER fail_api_keys BEFORE UPDATE ON api_keys "
        "BEGIN SELECT RAISE(ABORT, 'injected write failure'); END",
    }
    conn = sqlite3.connect(str(db_path))
    conn.execute(triggers[table])
    conn.commit()
    conn.close()


def _credentials(db_path: Path, user: User) -> tuple[str, str]:
    token, _session = create_session(db_path, user.id)
    raw_key, _key = create_api_key(db_path, user.id, "ci")
    return token, raw_key


def _assert_untouched(db_path: Path, before: User, token: str, raw_key: str) -> None:
    after = db.get_user_by_id(db_path, before.id)
    assert after is not None
    assert after.password_hash == before.password_hash
    assert after.must_change_password is before.must_change_password
    assert validate_session(db_path, token, refresh_activity=False) is not None
    assert validate_api_key(db_path, raw_key, record_use=False) is not None


@pytest.mark.unit
class TestCliResetIsAllOrNothing:
    @pytest.mark.parametrize("table", ["sessions", "api_keys"])
    def test_failed_write_changes_nothing_and_prints_no_password(
        self, tmp_path: Path, table: str
    ) -> None:
        project_root = _setup_project(tmp_path)
        db_path = project_root / ".dango" / "auth.db"
        user = _add_user(project_root, email="user@test.com")
        token, raw_key = _credentials(db_path, user)
        _fail_updates_on(db_path, table)
        with (
            patch("dango.cli.utils.find_project_root", return_value=project_root),
            patch("dango.auth.security.generate_temp_password", return_value=_TEMP),
        ):
            result = CliRunner().invoke(cli, ["auth", "reset-password", "user@test.com"])
        assert result.exit_code != 0
        assert _TEMP not in result.output
        _assert_untouched(db_path, user, token, raw_key)

    def test_success_does_all_three(self, tmp_path: Path) -> None:
        project_root = _setup_project(tmp_path)
        db_path = project_root / ".dango" / "auth.db"
        user = _add_user(project_root, email="user@test.com")
        token, raw_key = _credentials(db_path, user)
        with (
            patch("dango.cli.utils.find_project_root", return_value=project_root),
            patch("dango.auth.security.generate_temp_password", return_value=_TEMP),
        ):
            result = CliRunner().invoke(cli, ["auth", "reset-password", "user@test.com"])
        assert result.exit_code == 0
        assert _TEMP in result.output
        after = db.get_user_by_id(db_path, user.id)
        assert after is not None
        assert after.password_hash != user.password_hash
        assert after.must_change_password is True
        assert validate_session(db_path, token, refresh_activity=False) is None
        assert validate_api_key(db_path, raw_key, record_use=False) is None


@pytest.mark.unit
class TestWebResetIsAllOrNothing:
    @pytest.mark.parametrize("table", ["sessions", "api_keys"])
    def test_failed_write_changes_nothing_and_returns_no_password(
        self, tmp_path: Path, table: str
    ) -> None:
        client, db_path, _admin = _setup_admin_client(tmp_path)
        target = _make_user(db_path, email="user@example.com")
        token, raw_key = _credentials(db_path, target)
        _fail_updates_on(db_path, table)
        with patch("dango.web.routes.users.generate_temp_password", return_value=_TEMP):
            resp = client.post(
                f"/api/admin/users/{target.id}/reset-password", headers=_auth_headers()
            )
        assert resp.status_code == 500
        assert "Nothing was changed" in resp.json()["message"]
        assert _TEMP not in resp.text
        assert "temp_password" not in resp.text
        assert "injected" not in resp.text
        _assert_untouched(db_path, target, token, raw_key)

    def test_success_returns_password_after_all_three(self, tmp_path: Path) -> None:
        client, db_path, _admin = _setup_admin_client(tmp_path)
        target = _make_user(db_path, email="user@example.com")
        token, raw_key = _credentials(db_path, target)
        with patch("dango.web.routes.users.generate_temp_password", return_value=_TEMP):
            resp = client.post(
                f"/api/admin/users/{target.id}/reset-password", headers=_auth_headers()
            )
        assert resp.status_code == 200
        assert resp.json()["temp_password"] == _TEMP
        assert validate_session(db_path, token, refresh_activity=False) is None
        assert validate_api_key(db_path, raw_key, record_use=False) is None


@pytest.mark.unit
def test_reset_of_one_user_leaves_another_users_credentials(tmp_path: Path) -> None:
    from dango.auth.password_reset import reset_user_password
    from dango.auth.security import hash_password

    client, db_path, _admin = _setup_admin_client(tmp_path)
    target = _make_user(db_path, email="user@example.com")
    bystander = _make_user(db_path, email="other@example.com")
    other_token, other_key = _credentials(db_path, bystander)
    _credentials(db_path, target)
    reset_user_password(db_path, target.id, hash_password(_TEMP))
    assert validate_session(db_path, other_token, refresh_activity=False) is not None
    assert validate_api_key(db_path, other_key, record_use=False) is not None
    assert client is not None


@pytest.mark.unit
def test_reset_of_unknown_user_raises_and_changes_nothing(tmp_path: Path) -> None:
    from dango.auth.password_reset import reset_user_password
    from dango.auth.security import hash_password
    from dango.exceptions import UserNotFoundError

    _client, db_path, _admin = _setup_admin_client(tmp_path)
    bystander = _make_user(db_path, email="other@example.com")
    token, raw_key = _credentials(db_path, bystander)
    with pytest.raises(UserNotFoundError):
        reset_user_password(db_path, "no-such-id", hash_password(_TEMP))
    _assert_untouched(db_path, bystander, token, raw_key)


@pytest.mark.unit
class TestOwnPasswordChangeIsAllOrNothing:
    """`POST /api/auth/change-password` saves the password, sessions and API keys together."""

    _NEW = "a-Brand-New-pass-77!"

    @pytest.mark.parametrize("table", ["sessions", "api_keys"])
    def test_failed_write_changes_nothing_and_logs_no_password(
        self, tmp_path: Path, table: str
    ) -> None:
        from unittest.mock import MagicMock

        from tests.unit.test_web_auth_2fa import _TEST_PASSWORD, _authed, _hdrs

        client, db_path, user = _authed(tmp_path)
        token, raw_key = _credentials(db_path, user)
        _fail_updates_on(db_path, table)
        log = MagicMock()
        with patch("dango.web.routes.auth.logger", log):
            resp = client.post(
                "/api/auth/change-password",
                json={"current_password": _TEST_PASSWORD, "new_password": self._NEW},
                headers=_hdrs(),
            )
        assert resp.status_code == 500
        assert "Nothing was changed" in resp.json()["message"]
        assert self._NEW not in resp.text
        assert "injected" not in resp.text
        assert self._NEW not in repr(log.mock_calls)
        _assert_untouched(db_path, user, token, raw_key)

    def test_success_clears_must_change_and_revokes_in_one_step(self, tmp_path: Path) -> None:
        from tests.unit.test_web_auth_2fa import _TEST_PASSWORD, _authed, _hdrs

        client, db_path, user = _authed(tmp_path, must_change_password=True)
        token, raw_key = _credentials(db_path, user)
        resp = client.post(
            "/api/auth/change-password",
            json={"current_password": _TEST_PASSWORD, "new_password": self._NEW},
            headers=_hdrs(),
        )
        assert resp.status_code == 200
        after = db.get_user_by_id(db_path, user.id)
        assert after is not None
        assert after.must_change_password is False
        assert after.password_hash != user.password_hash
        assert validate_session(db_path, token, refresh_activity=False) is None
        assert validate_api_key(db_path, raw_key, record_use=False) is None

    def test_function_keeps_the_flag_off_when_asked(self, tmp_path: Path) -> None:
        from dango.auth.password_reset import reset_user_password
        from dango.auth.security import hash_password

        _client, db_path, _admin = _setup_admin_client(tmp_path)
        target = _make_user(db_path, email="user@example.com")
        updated = reset_user_password(
            db_path, target.id, hash_password(_TEMP), must_change_password=False
        )
        assert updated.must_change_password is False
        again = reset_user_password(db_path, target.id, hash_password(_TEMP))
        assert again.must_change_password is True


@pytest.mark.unit
def test_held_write_lock_changes_nothing(tmp_path: Path) -> None:
    """Another writer holds the database: the reset fails and nothing is changed."""
    from dango.auth.password_reset import reset_user_password
    from dango.auth.security import hash_password

    _client, db_path, _admin = _setup_admin_client(tmp_path)
    target = _make_user(db_path, email="user@example.com")
    token, raw_key = _credentials(db_path, target)

    def quick_connect(path: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(str(path), timeout=0.2)
        conn.row_factory = sqlite3.Row
        return conn

    holder = sqlite3.connect(str(db_path))
    holder.execute("BEGIN IMMEDIATE")
    try:
        with (
            patch("dango.auth.password_reset._connect", quick_connect),
            pytest.raises(sqlite3.OperationalError),
        ):
            reset_user_password(db_path, target.id, hash_password(_TEMP))
    finally:
        holder.rollback()
        holder.close()
    _assert_untouched(db_path, target, token, raw_key)
