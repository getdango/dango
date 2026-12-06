"""tests/unit/test_metabase_setup_interrupted_save.py

Metabase first setup interrupted after the admin password became active but before metabase.yml
was written is recovered by the next setup, and the site-URL rewrite of metabase.yml is atomic.
"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def _response(status_code: int, payload: object | None = None) -> MagicMock:
    response = MagicMock(status_code=status_code, text="")
    response.json.return_value = payload
    return response


def _setup_patches(stack: ExitStack, session: MagicMock, store: MagicMock) -> None:
    stack.enter_context(
        patch("dango.platform.docker.get_compose_project_name", return_value="dango-test")
    )
    stack.enter_context(
        patch("dango.visualization.metabase._wait_for_metabase_log_ready", return_value=False)
    )
    stack.enter_context(
        patch("dango.visualization.metabase.wait_for_metabase_ready", return_value=True)
    )
    stack.enter_context(
        patch("dango.visualization.metabase.requests.Session", return_value=session)
    )
    stack.enter_context(
        patch("dango.visualization.metabase.MetabaseCredentialStore", return_value=store)
    )


def _initialized_session(login_status: int) -> MagicMock:
    """Metabase already has an admin (no setup token); the first login answers ``login_status``."""
    session = MagicMock()
    session.get.side_effect = [
        _response(200, {"setup-token": None}),
        _response(200, {"data": []}),
        _response(200, {"data": []}),
        _response(200, []),
    ]
    logins = [_response(login_status, {"id": "session-1"})]
    rest = [
        _response(200, {"id": 7}),  # DuckDB connection
        _response(200),  # Shared collection
        _response(200),  # Personal collection
        _response(200, {"id": "verified-session"}),  # final verification
    ]
    session.post.side_effect = logins + rest
    session.put.return_value = _response(200)
    return session


@pytest.mark.unit
class TestInterruptedSetupIsRecovered:
    def test_active_credential_is_tried_before_a_new_random_one(self, tmp_path: Path) -> None:
        """Password active, metabase.yml missing: sign in with the saved password and finish."""
        from dango.visualization.metabase import setup_metabase

        session = _initialized_session(200)
        store = MagicMock()
        store.load_pending.return_value = None
        store.load.return_value = "saved-active-password"
        with ExitStack() as stack:
            _setup_patches(stack, session, store)
            write_metadata = stack.enter_context(
                patch("dango.visualization.metabase.write_metabase_metadata")
            )
            result = setup_metabase(tmp_path, "Test Project", "admin@example.com")

        assert result["success"] is True
        first_login = session.post.call_args_list[0]
        assert first_login.args[0].endswith("/api/session")
        assert first_login.kwargs["json"]["password"] == "saved-active-password"
        store.save_pending.assert_called_once_with("saved-active-password")
        store.promote_pending.assert_called_once_with()
        assert write_metadata.call_args.args[1]["admin"] == {"email": "admin@example.com"}

    def test_rejected_active_credential_makes_one_attempt_only(self, tmp_path: Path) -> None:
        """A wrong saved password is not followed by a second guess (login throttling)."""
        from dango.visualization.metabase import setup_metabase

        session = _initialized_session(401)
        store = MagicMock()
        store.load_pending.return_value = None
        store.load.return_value = "stale-password"
        with ExitStack() as stack:
            _setup_patches(stack, session, store)
            result = setup_metabase(tmp_path, "Test Project", "admin@example.com")

        assert result["success"] is False
        assert any("repair-admin" in error for error in result["errors"])
        assert session.post.call_count == 1
        store.promote_pending.assert_not_called()
        store.save_pending.assert_not_called()

    def test_without_a_saved_credential_the_old_path_is_unchanged(self, tmp_path: Path) -> None:
        from dango.visualization.metabase import setup_metabase

        session = _initialized_session(401)
        store = MagicMock()
        store.load_pending.return_value = None
        store.load.return_value = None
        with ExitStack() as stack:
            _setup_patches(stack, session, store)
            result = setup_metabase(tmp_path, "Test Project", "admin@example.com")

        assert result["success"] is False
        assert session.post.call_count == 1
        sent = session.post.call_args_list[0].kwargs["json"]["password"]
        assert isinstance(sent, str) and len(sent) >= 32


def _write_metadata(root: Path) -> Path:
    path = root / ".dango" / "metabase.yml"
    path.parent.mkdir()
    path.write_text(
        "metabase_url: http://metabase.test\n"
        "admin:\n  email: admin@example.com\n"
        "database:\n  id: 5\n"
        "site_url_set: false\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _catch_up(root: Path) -> None:
    from dango.visualization.metabase import _apply_metabase_site_url_catchup

    with (
        patch("dango.config.helpers.is_cloud_mode", return_value=False),
        patch("dango.platform.local.network.NetworkConfig.get_project_info", return_value=None),
        patch("dango.visualization.metabase._set_metabase_site_url", return_value=True),
    ):
        _apply_metabase_site_url_catchup(MagicMock(), "http://metabase.test", root, session_id="s")


@pytest.mark.unit
class TestSiteUrlCatchupWritesAtomically:
    def test_cut_off_write_leaves_the_original_file(self, tmp_path: Path) -> None:
        path = _write_metadata(tmp_path)
        original = path.read_bytes()
        with patch("yaml.safe_dump", side_effect=OSError("disk full")):
            _catch_up(tmp_path)
        assert path.read_bytes() == original
        assert [p.name for p in path.parent.iterdir()] == ["metabase.yml"]

    def test_success_keeps_other_keys_and_sets_the_flag(self, tmp_path: Path) -> None:
        import yaml

        path = _write_metadata(tmp_path)
        _catch_up(tmp_path)
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["site_url_set"] is True
        assert data["admin"] == {"email": "admin@example.com"}
        assert data["database"] == {"id": 5}
        assert data["metabase_url"] == "http://metabase.test"
        assert [p.name for p in path.parent.iterdir()] == ["metabase.yml"]


@pytest.mark.unit
class TestUpdateMetadataRefusesNewPasswords:
    """`update_metabase_metadata` rewrites a file; it never adds or changes a password in it."""

    def _file(self, root: Path, admin: dict[str, str]) -> Path:
        import yaml

        path = root / ".dango" / "metabase.yml"
        path.parent.mkdir()
        path.write_text(
            yaml.safe_dump({"metabase_url": "http://metabase.test", "admin": admin}),
            encoding="utf-8",
            newline="\n",
        )
        return path

    def test_unchanged_legacy_password_is_kept(self, tmp_path: Path) -> None:
        import yaml

        from dango.security.metabase_config import update_metabase_metadata

        path = self._file(tmp_path, {"email": "a@example.com", "password": "legacy"})
        update_metabase_metadata(
            tmp_path,
            {
                "metabase_url": "http://metabase.test",
                "admin": {"email": "a@example.com", "password": "legacy"},
                "site_url_set": True,
            },
        )
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["admin"]["password"] == "legacy"
        assert data["site_url_set"] is True

    @pytest.mark.parametrize(
        "metadata",
        [
            {"admin": {"email": "a@example.com", "password": "new-one"}},
            {"admin": {"email": "a@example.com"}, "password": "top"},
            {"admin": {"email": "a@example.com"}, "database": {"client_secret": "s"}},
            {"admin": {"email": "a@example.com"}, "extra": {"Admin_Password": "p"}},
        ],
    )
    def test_new_or_changed_password_is_refused_and_file_kept(
        self, tmp_path: Path, metadata: dict[str, object]
    ) -> None:
        from dango.security.metabase_config import (
            MetabaseConfigurationError,
            update_metabase_metadata,
        )

        path = self._file(tmp_path, {"email": "a@example.com", "password": "legacy"})
        original = path.read_bytes()
        with pytest.raises(MetabaseConfigurationError):
            update_metabase_metadata(tmp_path, metadata)
        assert path.read_bytes() == original
        assert [p.name for p in path.parent.iterdir()] == ["metabase.yml"]

    def test_password_is_refused_when_the_file_held_none(self, tmp_path: Path) -> None:
        from dango.security.metabase_config import (
            MetabaseConfigurationError,
            update_metabase_metadata,
        )

        self._file(tmp_path, {"email": "a@example.com"})
        with pytest.raises(MetabaseConfigurationError):
            update_metabase_metadata(
                tmp_path, {"admin": {"email": "a@example.com", "password": "new"}}
            )


@pytest.mark.unit
def test_adopted_credential_success_line_does_not_say_default_credentials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from dango.visualization.metabase import setup_metabase

    session = _initialized_session(200)
    store = MagicMock()
    store.load_pending.return_value = None
    store.load.return_value = "saved-active-password"
    with ExitStack() as stack:
        _setup_patches(stack, session, store)
        stack.enter_context(patch("dango.visualization.metabase.write_metabase_metadata"))
        setup_metabase(tmp_path, "Test Project", "admin@example.com")
    out = capsys.readouterr().out
    assert "trying the saved admin credential" in out
    assert "Login successful with default credentials" not in out
    assert "saved admin credential" in out.split("trying the saved admin credential", 1)[1]
