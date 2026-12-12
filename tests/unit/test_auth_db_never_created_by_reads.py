"""tests/unit/test_auth_db_never_created_by_reads.py

Opening the auth database never creates ``auth.db``; only the migrations do. The middleware and
the WebSocket re-check look for the file and then open it. A removal between the two must not
leave an empty database behind (seen once as a flaky ``test_ws_revocation`` run on Windows).
"""

from __future__ import annotations

import sqlite3
import sys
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


@pytest.mark.parametrize(
    "folder",
    [
        "plain",
        "with space",
        "hash#and&amp",
        "pct%20sign",
        pytest.param(
            "question?mark",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="'?' is not allowed in Windows file names"
            ),
        ),
    ],
)
def test_an_existing_database_still_opens(tmp_path: Path, folder: str) -> None:
    db_path = tmp_path / folder / "auth.db"
    db_path.parent.mkdir()
    MigrationRunner(db_path=db_path, db_name="auth", migrations_dir=_MIGRATIONS).apply_pending()

    assert db.get_user_by_email(db_path, "a@example.com") is None
    assert db.list_users(db_path) == []
    assert not (tmp_path / folder / "auth.db?mode=rw").exists()


class _Stop(Exception):
    pass


@pytest.mark.parametrize(
    ("windows_path", "expected"),
    [
        # a UNC share: SQLite rejects a URI with a host part, so the plain path is opened
        (r"\\server\share\proj\.dango\auth.db", (r"\\server\share\proj\.dango\auth.db", {})),
        # a drive letter: a file URI that never creates the file
        (r"C:\Users\Jo Ann\proj\.dango\auth.db", None),
        # the same drive with the extended-length prefix is a local file, not a share
        (r"\\?\C:\Users\Jo Ann\proj\.dango\auth.db", None),
        # an extended-length UNC share stays a share
        (
            r"\\?\UNC\server\share\proj\.dango\auth.db",
            (r"\\?\UNC\server\share\proj\.dango\auth.db", {}),
        ),
    ],
)
def test_windows_paths_pick_the_right_open(
    monkeypatch: pytest.MonkeyPatch, windows_path: str, expected: tuple[str, dict[str, bool]] | None
) -> None:
    from pathlib import PureWindowsPath

    class _Resolvable:
        def __init__(self, _value: object) -> None:
            pass

        def absolute(self) -> PureWindowsPath:
            return PureWindowsPath(windows_path)

    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        seen.append((args, kwargs))
        raise _Stop

    monkeypatch.setattr(db, "Path", _Resolvable)
    monkeypatch.setattr(db.sqlite3, "connect", connect)
    with pytest.raises(_Stop):
        db._connect(Path("auth.db"))

    if expected is not None:
        assert seen == [((expected[0],), expected[1])]
    else:
        assert seen == [(("file:///C:/Users/Jo%20Ann/proj/.dango/auth.db?mode=rw",), {"uri": True})]


@pytest.mark.skipif(sys.platform != "win32", reason="the \\\\?\\ prefix is a Windows path form")
def test_an_extended_length_path_to_a_missing_database_creates_nothing(tmp_path: Path) -> None:
    # Path.resolve() keeps this prefix when the file is removed during its lookup; the UNC check
    # then opened it with a plain connect, which created an empty auth.db.
    db_path = tmp_path / "auth.db"
    with pytest.raises(sqlite3.OperationalError):
        db._connect(Path("\\\\?\\" + str(db_path.absolute())))
    assert not db_path.exists()
