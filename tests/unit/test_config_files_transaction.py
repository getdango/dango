"""tests/unit/test_config_files_transaction.py

`.env`, `.dlt/secrets.toml`, `.dlt/config.toml`, `monitors.yml` and `auth.yml`: another writer acts
between this one's read and its save, and both changes are in the file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from dango.config.loader import ConfigLoader
from tests.unit.config_race_helpers import SecondWriter

pytestmark = pytest.mark.unit


@pytest.fixture
def project(tmp_path: Path, sample_config) -> Path:
    from dango.config.helpers import save_config

    save_config(sample_config, tmp_path)
    return tmp_path


class TestFilesKeepParallelChanges:
    def test_env_template(self, tmp_path: Path) -> None:
        from dango.cli import env_helpers

        (tmp_path / ".dango").mkdir()  # a Dango project
        env = tmp_path / ".env"
        env.write_text("EXISTING=1\n", encoding="utf-8")
        second = SecondWriter(
            action=lambda: env_helpers.create_env_template(
                env, [{"name": "VAR_B", "help": "b"}], backup=False
            )
        )
        real = env_helpers.read_env_text

        def read_then_second_writer(path: Path) -> str:
            text = real(path)
            second.start_and_wait_a_moment()
            return text

        with patch.object(env_helpers, "read_env_text", read_then_second_writer):
            env_helpers.create_env_template(env, [{"name": "VAR_A", "help": "a"}], backup=False)
        second.finish()

        text = env.read_text(encoding="utf-8")
        assert "VAR_A=" in text and "VAR_B=" in text and "EXISTING=1" in text

    def test_secrets_toml_template(self, tmp_path: Path) -> None:
        (tmp_path / ".dango").mkdir()  # a Dango project
        from dango.ingestion.sources import setup_service

        (tmp_path / ".dlt").mkdir()
        secrets = tmp_path / ".dlt" / "secrets.toml"
        secrets.write_text("[other]\nkey = 1\n", encoding="utf-8")
        second = SecondWriter(
            action=lambda: setup_service.write_secrets_toml_template(
                tmp_path, "salesforce", "sf_b", {}
            )
        )
        real_defaultdict = setup_service.defaultdict

        def build_vars_then_second_writer(*args: Any, **kwargs: Any) -> Any:
            second.start_and_wait_a_moment()  # after the file was read, before it is written
            return real_defaultdict(*args, **kwargs)

        with patch.object(setup_service, "defaultdict", build_vars_then_second_writer):
            setup_service.write_secrets_toml_template(tmp_path, "salesforce", "sf_a", {})
        second.finish()

        text = secrets.read_text(encoding="utf-8")
        assert "[sources.sf_a." in text and "[sources.sf_b." in text and "[other]" in text

    def test_credential_manager_config_toml(self, tmp_path: Path) -> None:
        (tmp_path / ".dango").mkdir()  # a Dango project
        from dango.config.credentials import CredentialManager

        manager = CredentialManager(tmp_path)
        manager.dlt_dir.mkdir()
        manager.save_config({"sources": {"base": {"k": 1}}})
        second = SecondWriter(action=lambda: manager.save_config({"sources": {"b": {"k": 2}}}))
        real = CredentialManager.load_config

        def load_then_second_writer(self: CredentialManager) -> Any:
            loaded = real(self)
            second.start_and_wait_a_moment()
            return loaded

        with patch.object(CredentialManager, "load_config", load_then_second_writer):
            manager.save_config({"sources": {"a": {"k": 3}}})
        second.finish()

        assert set(manager.load_config()["sources"]) == {"base", "a", "b"}

    def test_oauth_storage_delete(self, tmp_path: Path) -> None:
        (tmp_path / ".dango").mkdir()  # a Dango project
        from dango.config.credentials import CredentialManager
        from dango.oauth.storage import OAuthStorage

        manager = CredentialManager(tmp_path)
        manager.dlt_dir.mkdir()
        manager.save_secrets({"sources": {"facebook_ads": {"access_token": "t"}}})
        storage = OAuthStorage(tmp_path)
        second = SecondWriter(
            action=lambda: manager.save_secrets({"sources": {"other": {"k": "v"}}})
        )
        real = OAuthStorage._load_secrets

        def load_then_second_writer(self: OAuthStorage) -> Any:
            loaded = real(self)
            second.start_and_wait_a_moment()
            return loaded

        with patch.object(OAuthStorage, "_load_secrets", load_then_second_writer):
            storage.delete("facebook_ads")
        second.finish()

        sources = manager.load_secrets()["sources"]
        assert "other" in sources
        assert "access_token" not in sources.get("facebook_ads", {})

    def test_add_monitors(self, project: Path) -> None:
        from dango.analysis import config as monitors_config
        from dango.analysis.models import MonitorConfig

        def monitor(name: str) -> MonitorConfig:
            return MonitorConfig(name=name, source_table="raw.t", value_expression="count(*)")

        second = SecondWriter(
            action=lambda: monitors_config.add_monitors_to_config(project, [monitor("mon_b")])
        )
        real = monitors_config.load_monitors_config

        def load_then_second_writer(root: Path) -> Any:
            loaded = real(root)
            second.start_and_wait_a_moment()
            return loaded

        with patch.object(monitors_config, "load_monitors_config", load_then_second_writer):
            monitors_config.add_monitors_to_config(project, [monitor("mon_a")])
        second.finish()

        names = {m.name for m in real(project).monitors}
        assert names == {"mon_a", "mon_b"}

    def test_auth_enabled_flag(self, project: Path) -> None:
        from dango.auth.admin import get_auth_config_path, set_auth_enabled

        path = get_auth_config_path(project)
        loader = ConfigLoader(project)
        path.write_text("enabled: true\n", encoding="utf-8")

        def other() -> None:
            with loader.config_lock():
                data = loader.load_yaml(path)
                data["note"] = "kept"
                loader.save_yaml(data, path)

        second = SecondWriter(action=other)
        real = ConfigLoader.load_yaml

        def load_then_second_writer(self: ConfigLoader, file_path: Path) -> Any:
            loaded = real(self, file_path)
            if file_path == path:
                second.start_and_wait_a_moment()
            return loaded

        with patch.object(ConfigLoader, "load_yaml", load_then_second_writer):
            set_auth_enabled(project, enabled=False)
        second.finish()

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data == {"enabled": False, "note": "kept"}
