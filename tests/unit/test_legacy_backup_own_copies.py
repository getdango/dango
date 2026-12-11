"""tests/unit/test_legacy_backup_own_copies.py

The copies Dango makes itself (before an upgrade or a restore) are not reported as old backups,
and the warning never advises deleting them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from dango.security.legacy_backup_artifacts import (
    find_legacy_backup_artifacts,
    legacy_backup_artifact_warning,
)


def _backups(root: Path) -> Path:
    path = root / ".dango" / "backups"
    path.mkdir(parents=True)
    return path


@pytest.mark.unit
class TestOwnCopiesAreNotReported:
    def test_pre_upgrade_folders_alone(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "pre-upgrade-20261201T101500Z").mkdir()
        (backups / "pre-upgrade-20261201T101500Z-a1b2c3").mkdir()
        assert find_legacy_backup_artifacts(tmp_path) == []
        assert legacy_backup_artifact_warning(tmp_path) is None

    def test_pre_restore_archives_alone(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "pre-restore-20261201-101500-k3j_x9q2.tar.gz").write_bytes(b"x")
        assert find_legacy_backup_artifacts(tmp_path) == []

    def test_all_kinds_together_with_the_comment_copies(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "comments").mkdir()
        (backups / "pre-upgrade-20261201T101500Z").mkdir()
        (backups / "pre-restore-20261201-101500-k3j_x9q2.tar.gz").write_bytes(b"x")
        assert find_legacy_backup_artifacts(tmp_path) == []

    def test_an_unfinished_pre_restore_archive_is_not_reported(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "pre-restore-20261201-101500-k3j_x9q2.tar.gz.part").write_bytes(b"x")
        (backups / "pre-restore-20261201-101501-a1b2c3d4.tar.gz.4242.part").write_bytes(b"x")
        assert find_legacy_backup_artifacts(tmp_path) == []

    def test_init_force_copies_alone(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "init-force-20261201T101500Z").mkdir()
        (backups / "init-force-20261201T101500Z-a1b2c3").mkdir()
        assert find_legacy_backup_artifacts(tmp_path) == []
        assert legacy_backup_artifact_warning(tmp_path) is None

    def test_replaced_ssh_keys_alone(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "ssh-keys").mkdir()
        assert find_legacy_backup_artifacts(tmp_path) == []


@pytest.mark.unit
class TestOtherFilesAreStillReported:
    def test_an_unknown_archive_alone_names_the_folder(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "old.tar.gz").write_bytes(b"x")
        assert find_legacy_backup_artifacts(tmp_path) == [backups]

    def test_an_old_style_pre_restore_name_is_still_reported(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        (backups / "pre-restore-20260101-101500.tar.gz").write_bytes(b"x")
        assert find_legacy_backup_artifacts(tmp_path) == [backups]

    def test_next_to_own_copies_only_the_other_file_is_named(self, tmp_path: Path) -> None:
        backups = _backups(tmp_path)
        own = backups / "pre-upgrade-20261201T101500Z"
        own.mkdir()
        old = backups / "old.tar.gz"
        old.write_bytes(b"x")
        found = find_legacy_backup_artifacts(tmp_path)
        assert found == [old]
        warning = legacy_backup_artifact_warning(tmp_path)
        assert warning is not None
        assert str(old) in warning
        assert str(own) not in warning
        assert str(backups) not in warning.replace(str(old), "")
