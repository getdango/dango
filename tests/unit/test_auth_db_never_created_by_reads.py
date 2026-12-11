"""tests/unit/test_auth_db_never_created_by_reads.py

Opening the auth database never creates ``auth.db``; only the migrations do. The middleware and
the WebSocket re-check look for the file and then open it. A removal between the two must not
leave an empty database behind (seen once as a flaky ``test_ws_revocation`` run on Windows).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from dango.auth import database as db
from dango.auth import sessions
from dango.migrations.runner import MigrationRunner

pytestmark = pytest.mark.unit

_MIGRATIONS = Path(__file__).resolve().parents[2] / "dango" / "migrations" / "auth"


def test_a_session_check_on_a_missing_database_creates_nothing(tmp_path: Path) -> None:
    db_path = tmp_path / ".dango" / "auth.db"
    db_path.parent.mkdir()

    with pytest.raises(sqlite3.OperationalError):
        sessions.validate_session(db_path, "token", refresh_activity=False)

    assert not db_path.exists()
    assert not Path(f"{db_path}-wal").exists()


def test_a_lookup_on_a_missing_database_creates_nothing(tmp_path: Path) -> None:
    db_path = tmp_path / "auth.db"
    with pytest.raises(sqlite3.OperationalError):
        db.get_user_by_email(db_path, "a@example.com")
    assert not db_path.exists()


@pytest.mark.parametrize("folder", ["plain", "with space", "hash#and?query", "pct%20sign"])
def test_an_existing_database_still_opens(tmp_path: Path, folder: str) -> None:
    db_path = tmp_path / folder / "auth.db"
    db_path.parent.mkdir()
    MigrationRunner(db_path=db_path, db_name="auth", migrations_dir=_MIGRATIONS).apply_pending()

    assert db.get_user_by_email(db_path, "a@example.com") is None
    assert db.list_users(db_path) == []
    assert not (tmp_path / folder / "auth.db?mode=rw").exists()
