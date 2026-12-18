"""tests/unit/test_local_restore_stopped_anywhere.py

A local restore stopped at any write: the next sync skips no row, or is refused until restored again.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories.dlt_state_projects import isolate_home
from tests.factories.restore_stop_runs import (
    KILL_CODE,
    NEWER,
    OLDER,
    Snapshot,
    killed_restore,
    prepare,
    restore,
    rows,
    stop_at,
    sync,
)

pytestmark = pytest.mark.unit

_LIVE = list(range(1, NEWER + 1))
_ARCHIVED = list(range(1, OLDER + 1))
#: What a completed restore's next sync gives: the state was reset, so an append table reloads.
_RELOADED = sorted(_ARCHIVED + _LIVE)


def _check(project: Path, archive: Path, where: str) -> str | None:
    """None when the case kept the rule, else what went wrong."""
    before = rows(project)
    if before not in (_LIVE, _ARCHIVED):
        return f"{where}: warehouse holds {before}"
    result = sync(project, NEWER)
    if result["status"] == "success":
        wanted = _LIVE if before == _LIVE else _RELOADED
        if rows(project) != wanted:
            return f"{where}: next sync left {rows(project)}, warehouse had {before}"
        return None
    if "did not finish" not in result.get("error", ""):
        return f"{where}: next sync failed: {result.get('error')}"
    if rows(project) != before:
        return f"{where}: refused sync changed the rows"
    # What the message says to do: restore again, then sync.
    if restore(project, archive) is not None:
        return f"{where}: restoring again failed"
    result = sync(project, NEWER)
    if result["status"] != "success" or rows(project) != _RELOADED:
        return f"{where}: after restoring again: {result.get('error')} {rows(project)}"
    return None


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Snapshot, int]:
    home = tmp_path / "home"
    isolate_home(monkeypatch, home)
    project = tmp_path / "project"
    archive = prepare(project)
    snapshot = Snapshot(tmp_path, project, home)
    with stop_at(project, 0, None) as writes:
        assert restore(project, archive) is None
    assert any("warehouse.duckdb" in w for w in writes), writes
    assert _check(project, archive, "uninterrupted") is None
    assert rows(project) == _RELOADED
    return project, archive, snapshot, len(writes)


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_an_exception_or_interrupt_at_any_write_loses_no_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[BaseException]
) -> None:
    project, archive, snapshot, count = _setup(tmp_path, monkeypatch)
    broken: list[str] = []
    for number in range(1, count + 1):
        snapshot.put_back()
        with stop_at(project, number, failure) as writes:
            restore(project, archive)
        problem = _check(project, archive, f"{failure.__name__} before write {writes[number - 1]}")
        broken += [problem] if problem else []
    assert not broken, "\n".join(broken)


def test_a_kill_at_any_write_loses_no_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, archive, snapshot, count = _setup(tmp_path, monkeypatch)
    broken: list[str] = []
    for number in range(1, count + 1):
        snapshot.put_back()
        code = killed_restore(project, archive, number)
        assert code == KILL_CODE, f"write {number} was never reached"
        problem = _check(project, archive, f"kill before write {number}")
        broken += [problem] if problem else []
    assert not broken, "\n".join(broken)
