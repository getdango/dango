"""tests/unit/test_local_backup_damaged_archive.py

A stopped restore does not leave an empty file that `dango backup` lists as a backup, and a
cut-off archive is refused with a plain message.
"""

from __future__ import annotations

import re
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

_LB = "dango.cli.commands.local_backup"


def _invoke(project: Path, args: list[str]) -> Any:
    from dango.cli.commands.local_backup import backup_group

    with patch(f"{_LB}.require_project_context", return_value=project):
        return CliRunner().invoke(backup_group, args, obj={"project_root": project})


def _plain(result: Any) -> str:
    """The command output without colour codes, on one line."""
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).split())


def _good_archive(path: Path) -> None:
    content = path.parent / "content"
    (content / "data").mkdir(parents=True)
    (content / "data" / "notes.txt").write_text("x" * 200_000, encoding="utf-8")
    with tarfile.open(path, mode="w:gz") as tf:
        tf.add(str(content), arcname="backup-20260101-000000")


@pytest.mark.unit
class TestSafetyBackupInProgress:
    def test_a_stop_while_it_is_written_leaves_no_archive(self, tmp_path: Path) -> None:
        from dango.cli.commands.local_backup import _create_safety_backup

        (tmp_path / "dbt" / "models").mkdir(parents=True)
        (tmp_path / "dbt" / "models" / "a.sql").write_text("select 1", encoding="utf-8")

        with patch(f"{_LB}.add_tree", side_effect=KeyboardInterrupt):
            with pytest.raises(KeyboardInterrupt):
                _create_safety_backup(tmp_path)

        # nothing at all is left: neither an archive nor the unfinished `.part` file
        assert list((tmp_path / ".dango" / "backups").iterdir()) == []

    def test_while_it_is_written_no_archive_name_exists_yet(self, tmp_path: Path) -> None:
        """A process killed outright leaves no cleanup: what it leaves must not look finished."""
        from dango.cli.commands.local_backup import _create_safety_backup

        (tmp_path / "dbt" / "models").mkdir(parents=True)
        (tmp_path / "dbt" / "models" / "a.sql").write_text("select 1", encoding="utf-8")
        seen: list[list[str]] = []

        def look(*_args: Any, **_kwargs: Any) -> None:
            backups = tmp_path / ".dango" / "backups"
            seen.append([p.name for p in backups.glob("*.tar.gz")])

        with patch(f"{_LB}.add_tree", side_effect=look):
            _create_safety_backup(tmp_path)

        assert seen and all(names == [] for names in seen)

    def test_a_finished_one_is_a_normal_archive(self, tmp_path: Path) -> None:
        from dango.cli.commands.local_backup import _create_safety_backup

        (tmp_path / "dbt" / "models").mkdir(parents=True)
        (tmp_path / "dbt" / "models" / "a.sql").write_text("select 1", encoding="utf-8")

        path = _create_safety_backup(tmp_path)

        assert path is not None and path.name.endswith(".tar.gz")
        assert path.parent.joinpath(path.name).stat().st_size > 0
        assert [p.name for p in path.parent.iterdir()] == [path.name]


def _dead_pid() -> int:
    import subprocess
    import sys

    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


@pytest.mark.unit
class TestUnfinishedCopiesOfAnInterruptedRestore:
    NAME = "pre-restore-20261201-101500-k3j_x9q2.tar.gz.{pid}.part"

    def _project(self, tmp_path: Path) -> Path:
        (tmp_path / "dbt" / "models").mkdir(parents=True)
        (tmp_path / "dbt" / "models" / "a.sql").write_text("select 1", encoding="utf-8")
        (tmp_path / ".dango" / "backups").mkdir(parents=True)
        return tmp_path

    def test_the_listing_says_they_are_safe_to_delete(self, tmp_path: Path) -> None:
        backups = self._project(tmp_path) / ".dango" / "backups"
        (backups / self.NAME.format(pid=_dead_pid())).write_bytes(b"x")

        result = _invoke(tmp_path, [])

        assert "unfinished restore copy" in _plain(result)
        assert "safe to delete" in _plain(result)

    def test_the_next_restore_removes_only_the_dead_ones_it_named(self, tmp_path: Path) -> None:
        import os

        from dango.cli.commands.local_backup import _create_safety_backup

        backups = self._project(tmp_path) / ".dango" / "backups"
        dead = backups / self.NAME.format(pid=_dead_pid())
        live = backups / f"pre-restore-20261201-101501-a1b2c3d4.tar.gz.{os.getpid()}.part"
        mine_not = backups / "notes-from-the-user.part"  # not named by Dango
        for path in (dead, live, mine_not):
            path.write_bytes(b"x")

        _create_safety_backup(tmp_path)

        assert not dead.exists()
        assert live.exists() and mine_not.exists()


@pytest.mark.unit
class TestListing:
    def test_an_empty_archive_is_not_listed_as_a_backup(self, tmp_path: Path) -> None:
        backups = tmp_path / ".dango" / "backups"
        backups.mkdir(parents=True)
        (backups / "pre-restore-20261201-101500-k3j_x9q2.tar.gz").write_bytes(b"")
        _good_archive(backups / "backup-20260101-000000.tar.gz")

        result = _invoke(tmp_path, [])

        assert "backup-20260101-000000.tar.gz" in _plain(result)
        assert "pre-restore-20261201" not in _plain(result)


@pytest.mark.unit
class TestCutOffArchive:
    def test_restore_names_the_problem_and_changes_nothing(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        (project / "data").mkdir(parents=True)
        (project / "data" / "keep.txt").write_text("live", encoding="utf-8")
        good = tmp_path / "backup-20260101-000000.tar.gz"
        _good_archive(good)
        data = good.read_bytes()
        cut = tmp_path / "cut.tar.gz"
        cut.write_bytes(data[: len(data) * 2 // 3])

        result = _invoke(project, ["restore", str(cut), "--yes"])

        assert result.exit_code != 0
        assert "incomplete or damaged" in _plain(result)
        assert (project / "data" / "keep.txt").read_text(encoding="utf-8") == "live"
        assert not (project / ".dango" / "backups").exists()
