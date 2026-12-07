"""tests/unit/test_config_write_file_modes.py

The config transaction writes through `dango.utils.atomic_files`, so a saved config file is
treated as it was before the transaction existed: a symlinked file stays a link to its target, a
file's permission bits are kept, and a read-only file is refused (only `ConfigLoader.save_yaml`
replaces one, as it always has).
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from dango.analysis.config import save_monitors_config
from dango.analysis.models import MonitorsConfig
from dango.config.loader import ConfigLoader
from dango.config.models import SourcesConfig
from dango.config.transaction import write_config_text

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and permission bits"),
]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / ".dango").mkdir()
    return tmp_path


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class TestSymlinkedFilesKeepTheirLink:
    def test_a_symlinked_monitors_file_is_written_through_the_link(self, project: Path) -> None:
        shared = project / "shared-monitors.yml"
        shared.write_text("enabled: true\nmonitors: []\n", encoding="utf-8")
        link = project / ".dango" / "monitors.yml"
        link.symlink_to(shared)

        save_monitors_config(project, MonitorsConfig(enabled=False, monitors=[]))

        assert link.is_symlink()
        assert "enabled: false" in shared.read_text(encoding="utf-8")

    def test_a_symlinked_config_toml_is_written_through_the_link(self, project: Path) -> None:
        from dango.config.credentials import CredentialManager

        manager = CredentialManager(project)
        manager.dlt_dir.mkdir()
        shared = project / "shared-config.toml"
        shared.write_text("[load]\nkeep = 1\n", encoding="utf-8")
        manager.config_file.symlink_to(shared)

        manager.save_config({"sources": {"s": {"k": 2}}})

        assert manager.config_file.is_symlink()
        text = shared.read_text(encoding="utf-8")
        assert "keep = 1" in text and "[sources.s]" in text


class TestFileModeIsKept:
    def test_a_private_monitors_file_stays_private(self, project: Path) -> None:
        path = project / ".dango" / "monitors.yml"
        path.write_text("enabled: true\nmonitors: []\n", encoding="utf-8")
        path.chmod(0o600)

        save_monitors_config(project, MonitorsConfig(enabled=False, monitors=[]))

        assert _mode(path) == 0o600
        assert "enabled: false" in path.read_text(encoding="utf-8")

    def test_a_group_readable_config_toml_keeps_its_mode(self, project: Path) -> None:
        from dango.config.credentials import CredentialManager

        manager = CredentialManager(project)
        manager.dlt_dir.mkdir()
        manager.config_file.write_text("[load]\nk = 1\n", encoding="utf-8")
        manager.config_file.chmod(0o640)

        manager.save_config({"sources": {"s": {"k": 2}}})

        assert _mode(manager.config_file) == 0o640


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write read-only files"
)
class TestReadOnlyFiles:
    def test_a_read_only_monitors_file_is_refused_and_left_alone(self, project: Path) -> None:
        path = project / ".dango" / "monitors.yml"
        path.write_text("enabled: true\nmonitors: []\n", encoding="utf-8")
        path.chmod(0o444)

        with pytest.raises(PermissionError):
            save_monitors_config(project, MonitorsConfig(enabled=False, monitors=[]))

        assert path.read_text(encoding="utf-8") == "enabled: true\nmonitors: []\n"
        assert _mode(path) == 0o444

    def test_write_config_text_refuses_a_read_only_file_unless_told_to_replace_it(
        self, project: Path
    ) -> None:
        path = project / "x.toml"
        path.write_text("a = 1\n", encoding="utf-8")
        path.chmod(0o444)

        with pytest.raises(PermissionError):
            write_config_text(project, path, "a = 2\n")
        assert path.read_text(encoding="utf-8") == "a = 1\n"

        write_config_text(project, path, "a = 2\n", allow_read_only=True)
        assert path.read_text(encoding="utf-8") == "a = 2\n"

    def test_save_yaml_replaces_a_read_only_sources_file_as_it_always_has(
        self, project: Path
    ) -> None:
        loader = ConfigLoader(project)
        loader.save_sources_config(SourcesConfig(sources=[]))
        loader.sources_file.chmod(0o444)

        loader.save_sources_config(SourcesConfig(sources=[]))  # does not raise

        assert loader.sources_file.exists()
