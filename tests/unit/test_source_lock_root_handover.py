"""tests/unit/test_source_lock_root_handover.py

What root makes for a sync lock goes to the project's owner, and only when that is safe.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dango.ingestion.source_lock import source_sync_lock

NAME = "ev"

pytestmark = pytest.mark.unit


def _as_root(
    monkeypatch: pytest.MonkeyPatch, state: Path, euid: int = 0, project_uid: int = 1000
) -> list[tuple[int, int, int]]:
    """Simulate root: all that is made counts as root's, *state* as *project_uid*'s.

    Returns what is handed over, as (uid, gid, inode).
    """
    import os

    from dango.ingestion import source_lock

    real_stat, real_fstat = os.stat, os.fstat
    given: list[tuple[int, int, int]] = []

    class Owned:
        """The real stat result, with another owner."""

        def __init__(self, real: Any, uid: int, gid: int) -> None:
            self._real, self.st_uid, self.st_gid = real, uid, gid

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

    def stat_(path: Any, *a: Any, **k: Any) -> Any:
        found = real_stat(path, *a, **k)
        if Path(path) == state:
            return Owned(found, project_uid, project_uid)
        return found

    def fchown_(fd: int, uid: int, gid: int) -> None:
        given.append((uid, gid, real_fstat(fd).st_ino))

    monkeypatch.setattr(source_lock.os, "geteuid", lambda: euid, raising=False)
    monkeypatch.setattr(source_lock.os, "stat", stat_)
    monkeypatch.setattr(source_lock.os, "fstat", lambda fd: Owned(real_fstat(fd), 0, 0))
    monkeypatch.setattr(source_lock.os, "fchown", fchown_, raising=False)
    return given


@pytest.mark.parametrize(("euid", "project_uid", "handed"), [(0, 1000, 3), (0, 0, 0), (1, 1000, 0)])
def test_what_root_makes_for_a_lock_goes_to_the_projects_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    euid: int,
    project_uid: int,
    handed: int,
) -> None:
    """Root is simulated: everything made counts as root's, ``.dango/state`` as *project_uid*'s."""
    state = tmp_path / ".dango" / "state"
    state.mkdir(parents=True)
    given = _as_root(monkeypatch, state, euid, project_uid)
    with source_sync_lock(tmp_path, NAME) as refusal:
        assert refusal is None
        assert (state / "sync_locks" / f"source_{NAME}.holder.json").is_file()
    assert [g[:2] for g in given] == [(project_uid, project_uid)] * handed  # folder, lock, holder


def test_a_lock_folder_that_is_a_link_gets_nothing_handed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project's owner can point the folder anywhere; root must not give away what it makes there."""
    state = tmp_path / ".dango" / "state"
    elsewhere = tmp_path / "root-only"
    elsewhere.mkdir()
    state.mkdir(parents=True)
    (state / "sync_locks").symlink_to(elsewhere, target_is_directory=True)
    given = _as_root(monkeypatch, state)
    with source_sync_lock(tmp_path, NAME) as refusal:
        assert refusal is None  # the lock still works
        assert (elsewhere / f"source_{NAME}.lock").exists()
    assert given == []


def test_a_lock_file_with_a_second_name_is_not_handed_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hard link makes the file someone else's too; the folder and the holder note still go."""
    import os

    state = tmp_path / ".dango" / "state"
    locks = state / "sync_locks"
    locks.mkdir(parents=True)
    lock = locks / f"source_{NAME}.lock"
    lock.write_text("", encoding="utf-8")
    os.link(lock, tmp_path / "second-name")
    given = _as_root(monkeypatch, state)
    with source_sync_lock(tmp_path, NAME) as refusal:
        assert refusal is None
    assert len(given) == 2
    assert lock.stat().st_ino not in {inode for _, _, inode in given}
