"""tests/unit/test_undo_run.py

A dlt sync refused after it extracted undoes itself: old state back, its package deleted, written down
first (``undo.json``) so a kill, or a lock on Windows, at any step is finished by the next sync. Real
dlt and DuckDB through both sync methods; the kills are real hard kills of a child process.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from dango.ingestion import dlt_runner, undo_run
from tests.factories import undo_scenarios as ud
from tests.factories.failure_cases import (
    References,
    _run_in_child,
    copy_project,
    in_project,
    new_project,
    reset,
)
from tests.factories.failure_injection import Point

pytestmark = pytest.mark.unit

FINAL = {"dims": [1, 2, 3], "facts": [1, 2, 3, 4, 5]}


@pytest.fixture
def project(tmp_path: Path):
    root = new_project(tmp_path / "project")
    with in_project(root):
        yield root


def _prepared(project: Path, method: str) -> None:
    assert ud.sync(project, method, ud.BEFORE)["status"] == "success"
    assert ud.rows(project) == {"dims": [1, 2, 3], "facts": [1, 2]}


def _refused(result: dict) -> None:
    assert result["status"] == "failed"
    assert result.get("error_type") == "empty_replace_protection", result


@pytest.mark.parametrize("method", ud.METHODS)
def test_refused_run_undoes_itself_and_leaves_no_backup(project: Path, method: str) -> None:
    _prepared(project, method)
    _refused(ud.sync(project, method, ud.REFUSED))
    assert ud.backups(project) == []
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert ud.rows(project) == FINAL


@pytest.mark.parametrize("method", ud.METHODS)
def test_without_a_state_backup_the_package_and_state_are_kept(project: Path, method: str) -> None:
    """O1: nothing to put back, so nothing is deleted; the kept rows load once, with dims kept."""
    _prepared(project, method)
    with patch.object(dlt_runner.DltPipelineRunner, "_backup_dlt_state", return_value=None):
        _refused(ud.sync(project, method, ud.REFUSED))
    assert ud.rows(project) == {"dims": [1, 2, 3], "facts": [1, 2]}
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert ud.rows(project) == FINAL


@pytest.mark.parametrize("method", ud.METHODS)
def test_marker_that_cannot_be_removed_stops_the_next_sync_without_restoring_again(
    project: Path, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _prepared(project, method)
    with patch.object(undo_run, "remove_marker", side_effect=PermissionError("locked")):
        _refused(ud.sync(project, method, ud.REFUSED))
        (backup,) = ud.backups(project)
        assert (backup / "undo.json").exists()
        calls: list[int] = []
        real_put = undo_run.put_back_state
        with patch.object(
            undo_run, "put_back_state", lambda *a: (calls.append(1), real_put(*a))[1]
        ):
            stopped = ud.sync(project, method, ud.GOOD)
    assert stopped["status"] == "failed"
    assert "undo cannot be finished" in stopped["error"] and "undo.json" in stopped["error"]
    assert calls == [], "the state was put back a second time"
    assert ud.rows(project) == {"dims": [1, 2, 3], "facts": [1, 2]}  # nothing loaded
    # The lock goes away: the next sync finishes the undo, then loads once
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert ud.rows(project) == FINAL
    assert ud.backups(project) == []


@pytest.mark.parametrize("method", ud.METHODS)
def test_backup_folder_without_a_marker_is_left_alone(project: Path, method: str) -> None:
    """A 1.0.14 leftover, or one kept on purpose: never put back, never removed."""
    _prepared(project, method)
    old = ud.pipelines_dir(project) / f"{ud.NAME}_backup_20200101_000000"
    old.mkdir()
    (old / "state.json").write_text('{"stale": true}', encoding="utf-8")
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert (old / "state.json").read_text(encoding="utf-8") == '{"stale": true}'
    assert ud.rows(project)["facts"] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("method", ud.METHODS)
@pytest.mark.parametrize("where", ud.WHERE)
def test_kill_during_the_undo_is_finished_by_the_next_sync(
    tmp_path: Path, method: str, where: str
) -> None:
    root = new_project(tmp_path / "project")
    scenario = ud.SCENARIOS[f"{method}-{where}"]
    with in_project(root):
        scenario.prepare(root)
    refs = References(root, tmp_path / "pristine", {}, {}, [], [])
    copy_project(root, refs.pristine)
    project = reset(refs)
    point = Point("undo-kill", 1, "file", False, where)
    with in_project(project):
        killed, status = _run_in_child(f"{ud.__name__}:{method}-{where}", project, point)
        assert killed, status
        (backup,) = ud.backups(project)
        assert (backup / "undo.json").exists()  # the undo was written down before the kill
        assert ud.sync(project, method, ud.GOOD)["status"] == "success"
        assert ud.rows(project) == FINAL
        assert ud.backups(project) == []


@pytest.mark.parametrize("method", ud.METHODS)
def test_a_second_sync_after_the_finish_does_not_put_the_state_back(
    project: Path, method: str
) -> None:
    _prepared(project, method)
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    calls: list[int] = []
    with patch.object(undo_run, "put_back_state", lambda *a: calls.append(1)):
        assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert calls == [] and ud.rows(project) == FINAL


def _interrupted(project: Path, method: str, **patches) -> None:
    """A refused run with a real KeyboardInterrupt raised inside its undo."""
    try:
        result = ud.sync(project, method, ud.REFUSED)
    except KeyboardInterrupt:
        return
    assert result["status"] in ("interrupted", "failed"), result


@pytest.mark.parametrize("method", ud.METHODS)
@pytest.mark.parametrize("where", ["after_put_back", "in_drop"])
def test_ctrl_c_during_the_undo_keeps_the_marker_and_the_next_sync_finishes_it(
    project: Path, method: str, where: str
) -> None:
    _prepared(project, method)
    if where == "after_put_back":
        real = undo_run.put_back_state
        calls: list[int] = []

        def put_then_interrupt(*args):
            real(*args)
            if not calls:
                calls.append(1)
                raise KeyboardInterrupt

        patcher = patch.object(undo_run, "put_back_state", put_then_interrupt)
    else:
        patcher = patch.object(
            dlt_runner, "_drop_packages_of_this_run", side_effect=KeyboardInterrupt
        )
    with patcher:
        _interrupted(project, method)
    (backup,) = ud.backups(project)
    assert (backup / "undo.json").exists()
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert ud.rows(project) == FINAL
    assert ud.backups(project) == []


@pytest.mark.parametrize("method", ud.METHODS)
def test_a_package_that_cannot_be_deleted_is_kept_with_the_new_state_and_nothing_blocks(
    project: Path, method: str
) -> None:
    _prepared(project, method)
    with patch.object(dlt_runner, "_drop_packages_of_this_run", return_value=False):
        _refused(ud.sync(project, method, ud.REFUSED))
    assert ud.backups(project) == []  # no marker left to block anything
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert ud.rows(project) == FINAL


@pytest.mark.parametrize("method", ud.METHODS)
def test_a_delete_that_keeps_failing_does_not_block_the_next_sync_of_a_cut_short_undo(
    project: Path, method: str
) -> None:
    """The start-of-sync finish falls back the same way: new state back, package kept."""
    _prepared(project, method)
    real = undo_run.put_back_state

    def put_then_interrupt(*args):
        real(*args)
        raise KeyboardInterrupt

    with patch.object(undo_run, "put_back_state", put_then_interrupt):
        _interrupted(project, method)
    assert ud.backups(project)
    with patch.object(dlt_runner, "_drop_packages_of_this_run", return_value=False):
        assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert ud.rows(project) == FINAL
    assert ud.backups(project) == []


@pytest.mark.parametrize("method", ud.METHODS)
def test_a_backup_without_state_json_deletes_nothing(project: Path, method: str) -> None:
    _prepared(project, method)

    def backup_without_state(self, name):
        made = real_backup(self, name)
        (made / "state.json").unlink()
        return made

    real_backup = dlt_runner.DltPipelineRunner._backup_dlt_state
    with patch.object(dlt_runner.DltPipelineRunner, "_backup_dlt_state", backup_without_state):
        _refused(ud.sync(project, method, ud.REFUSED))
    assert ud.sync(project, method, ud.GOOD)["status"] == "success"
    assert ud.rows(project) == FINAL


def test_a_marker_in_a_folder_without_state_json_deletes_nothing(tmp_path: Path) -> None:
    backup = tmp_path / "p_backup_20260101_000000"
    backup.mkdir()
    undo_run.write_marker(backup, frozenset({"1700000000.1"}))
    dropped: list[object] = []
    problem, _ = undo_run.finish_undo(
        backup, tmp_path / "p", lambda ids: dropped.append(ids) or True, lambda ids: True
    )
    assert problem and "state.json" in problem and dropped == [] and backup.exists()


def test_a_marker_without_ids_never_puts_the_state_back(tmp_path: Path) -> None:
    backup, live = tmp_path / "p_backup_20260101_000000", tmp_path / "p"
    backup.mkdir()
    live.mkdir()
    (backup / "state.json").write_text("old", encoding="utf-8")
    (live / "state.json").write_text("newer after a later load", encoding="utf-8")
    undo_run.write_marker(backup, frozenset())
    assert undo_run.finish_undo(backup, live, lambda ids: True, lambda ids: True) == (None, False)
    assert (live / "state.json").read_text(encoding="utf-8") == "newer after a later load"
    assert not backup.exists()


def test_a_pipeline_finishes_only_its_own_backup_folders(tmp_path: Path) -> None:
    for name in ("shop_backup_20260101_000000", "shop_eu_backup_20260101_000000"):
        (tmp_path / name).mkdir()
        undo_run.write_marker(tmp_path / name, frozenset({"1.0"}))
    assert [p.name for p in undo_run.interrupted_undos(tmp_path, "shop")] == [
        "shop_backup_20260101_000000"
    ]
    assert [p.name for p in undo_run.interrupted_undos(tmp_path, "shop_eu")] == [
        "shop_eu_backup_20260101_000000"
    ]


# --- the helper alone ---


def test_marker_round_trip_and_rejects_ids_that_are_not_load_ids(tmp_path: Path) -> None:
    undo_run.write_marker(tmp_path, frozenset({"1700000000.123456"}))
    assert undo_run.read_marker(tmp_path) == frozenset({"1700000000.123456"})
    assert not list(tmp_path.glob("*.undo-tmp"))
    (tmp_path / "undo.json").write_text(json.dumps({"load_ids": ["../../data"]}), encoding="utf-8")
    with pytest.raises(ValueError):
        undo_run.read_marker(tmp_path)
    (tmp_path / "undo.json").write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        undo_run.read_marker(tmp_path)


def test_put_back_leaves_the_marker_out_and_makes_schemas_equal(tmp_path: Path) -> None:
    backup, live = tmp_path / "p_backup_20260101_000000", tmp_path / "p"
    (backup / "schemas").mkdir(parents=True)
    (backup / "state.json").write_text("old", encoding="utf-8")
    (backup / "schemas" / "a.json").write_text("old-a", encoding="utf-8")
    undo_run.write_marker(backup, frozenset({"1.0"}))
    (live / "schemas").mkdir(parents=True)
    (live / "state.json").write_text("new", encoding="utf-8")
    (live / "schemas" / "b.json").write_text("new-b", encoding="utf-8")
    (live / "load").mkdir()
    undo_run.put_back_state(backup, live)
    assert (live / "state.json").read_text(encoding="utf-8") == "old"
    assert sorted(p.name for p in (live / "schemas").iterdir()) == ["a.json"]
    assert not (live / "undo.json").exists() and (live / "load").is_dir()


def test_unreadable_marker_stops_without_deleting_anything(tmp_path: Path) -> None:
    backup = tmp_path / "p_backup_20260101_000000"
    backup.mkdir()
    (backup / "undo.json").write_text(json.dumps({"load_ids": ["../x"]}), encoding="utf-8")
    dropped: list[object] = []
    problem, _ = undo_run.finish_undo(
        backup, tmp_path / "p", lambda ids: dropped.append(ids) or True, lambda ids: True
    )
    assert problem and dropped == [] and backup.exists()
