"""tests/unit/test_stale_sync_state_failures.py

V3-1 (see `test_stale_sync_state.py`): the replacement of a stale project pipeline folder, failed,
interrupted and killed at every step, and every file it reads back made odd (garbage, huge, links,
unreadable, older or hand-made formats, foreign work folders). Rows stay exact and the next sync
continues; the user is never trapped. Real dlt pipelines and a real DuckDB under a throwaway HOME.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.factories.dlt_state_projects import (
    ids,
    isolate_home,
    run_sync,
)
from tests.factories.stale_state_runs import (
    AFTER_DOWNGRADE,
    NAME,
    REPO,
    check,
    downgraded,
    kept_old_folders,
    machine_folder,
    project_folder,
    upto,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


STEPS = [
    ("copy", 1),  # before the copy
    ("rename", 1),  # copy made, old folder not moved
    ("rename", 2),  # old folder moved aside, copy not in place: the project folder is missing
    ("rename", 3),  # copy in place, work folder not renamed to the kept name
]


class TestFailuresAndKills:
    """Every step of the write sequence: an error, an interrupt and a kill leave rows exact."""

    def _injected(self, kind: str, step: tuple[str, int]) -> Any:
        import dango.ingestion.stale_state as st

        calls = {"copy": 0, "rename": 0}
        real = {"copy": st._copy_checked, "rename": os.rename}

        def hit(what: str, *args: Any) -> Any:
            calls[what] += 1
            if (what, calls[what]) == step:
                if kind == "error":
                    raise OSError("injected")
                raise KeyboardInterrupt
            return real[what](*args)

        return (
            patch.object(st, "_copy_checked", side_effect=lambda *a: hit("copy", *a)),
            patch.object(st.os, "rename", side_effect=lambda *a: hit("rename", *a)),
        )

    @pytest.mark.parametrize("kind", ["error", "interrupt"])
    @pytest.mark.parametrize("step", STEPS)
    def test_an_error_or_interrupt_at_each_step(
        self, tmp_path: Path, kind: str, step: tuple[str, int]
    ) -> None:
        root = downgraded(tmp_path, "native")
        copy_patch, rename_patch = self._injected(kind, step)
        expected = OSError if kind == "error" else KeyboardInterrupt
        with copy_patch, rename_patch:
            if step == ("rename", 3) and kind == "error":
                assert check(root).refusal is None  # the kept name is best effort: copy in place
            else:
                with pytest.raises(expected):
                    check(root)
        assert (project_folder(root) / "state.json").is_file()  # never left without one
        assert ids(root, NAME) == AFTER_DOWNGRADE
        result = run_sync(root, "native", NAME, 12)
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])
        dot = root / ".dlt"
        if step == ("rename", 3):  # this process's work folder holds the old folder: kept
            assert len(list(dot.glob("pipelines.replacing-*"))) == 1
            with patch("dango.ingestion.stale_state._dead", return_value=True):
                check(root)  # a later process names it as kept
        assert list(dot.glob("pipelines.replacing-*")) == []
        assert len(kept_old_folders(root)) == 1  # the next sync replaced it if this one did not

    def test_a_failed_put_back_is_finished_by_the_next_sync(self, tmp_path: Path) -> None:
        """Moving the copy in and moving the old folder back both fail (a Windows lock): the
        work folder stays and the next sync (another process) puts the copy in place."""
        root = downgraded(tmp_path, "native")
        import dango.ingestion.stale_state as st

        real_rename = os.rename
        calls = {"n": 0}

        def locked(src: Any, dst: Any) -> None:
            calls["n"] += 1
            if calls["n"] >= 2:
                raise PermissionError("locked")
            real_rename(src, dst)

        with patch.object(st.os, "rename", side_effect=locked), pytest.raises(PermissionError):
            check(root)
        assert not project_folder(root).exists()
        with patch("dango.ingestion.stale_state._dead", return_value=True):
            result = run_sync(root, "native", NAME, 12)
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])
        assert len(kept_old_folders(root)) == 1

    @pytest.mark.parametrize("step", STEPS)
    def test_a_kill_at_each_step(self, tmp_path: Path, step: tuple[str, int]) -> None:
        root = downgraded(tmp_path, "native")
        probe = textwrap.dedent(
            f"""
            import os, sys
            sys.path.insert(0, {str(REPO)!r})
            from pathlib import Path
            from unittest.mock import patch
            import dango.ingestion.stale_state as st
            calls = {{"copy": 0, "rename": 0}}
            real = {{"copy": st._copy_checked, "rename": os.rename}}
            def hit(what, *args):
                calls[what] += 1
                if (what, calls[what]) == {step!r}:
                    os._exit(9)
                return real[what](*args)
            with patch.object(st, "_copy_checked", side_effect=lambda *a: hit("copy", *a)), \\
                 patch.object(st.os, "rename", side_effect=lambda *a: hit("rename", *a)):
                st.check_saved_position(Path({str(root)!r}), {NAME!r}, {NAME!r}, lambda: False)
            os._exit(0)
            """
        )
        done = subprocess.run([sys.executable, "-c", probe], cwd=root, timeout=120, check=False)
        assert done.returncode == 9
        assert ids(root, NAME) == AFTER_DOWNGRADE
        result = run_sync(root, "native", NAME, 12)
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])
        assert list((root / ".dlt").glob("pipelines.replacing-*")) == []
        assert len(kept_old_folders(root)) <= 1


class TestOddFiles:
    """Files read back that are garbage, huge, links, unreadable, older or hand-made: the user is
    never trapped (the sync runs as before, or is refused with a way out that works)."""

    def _machine_state(self, text: str) -> None:
        state = machine_folder() / "state.json"
        state.write_text(text, encoding="utf-8")

    @pytest.mark.parametrize(
        "text",
        ["not json", "[]", "{}", '{"_local": {"initial_cwd": 5}}', '{"_local": null}'],
    )
    def test_garbage_machine_state_is_never_continued_from(self, tmp_path: Path, text: str) -> None:
        root = downgraded(tmp_path, "native")
        self._machine_state(text)
        assert check(root) == type(check(root))()  # as before this fix: the project folder
        assert kept_old_folders(root) == []

    def test_a_hand_made_machine_state_naming_this_project_is_refused_not_continued(
        self, tmp_path: Path
    ) -> None:
        """Made here, no version hash (an older or hand-made format): never current."""
        root = downgraded(tmp_path, "native")
        self._machine_state(json.dumps({"_local": {"initial_cwd": str(root)}}))
        result = check(root)
        assert result.refusal is not None and "--full-refresh" in result.refusal
        assert kept_old_folders(root) == []
        assert run_sync(root, "native", NAME, 12, full_refresh=True)["status"] == "success"
        assert ids(root, NAME) == upto(12)

    def test_a_huge_machine_state_is_not_read(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        with patch("dango.ingestion.stale_state.MAX_STATE_BYTES", 10):
            assert check(root) == type(check(root))()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and modes")
    def test_a_linked_or_unreadable_machine_state_is_not_read(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        state = machine_folder() / "state.json"
        real = tmp_path / "real-state.json"
        shutil.copy2(state, real)
        state.unlink()
        state.symlink_to(real)
        os.utime(state, follow_symlinks=True)
        assert check(root) == type(check(root))()
        state.unlink()
        shutil.copy2(real, state)
        os.utime(state)
        state.chmod(0)
        try:
            assert check(root) == type(check(root))()
        finally:
            state.chmod(0o600)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
    def test_a_linked_machine_folder_is_not_used(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        moved = tmp_path / "elsewhere"
        machine_folder().rename(moved)
        machine_folder().symlink_to(moved)
        assert check(root) == type(check(root))()

    def test_a_garbage_project_state_is_replaced_by_the_current_one(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        state = project_folder(root) / "state.json"
        state.write_text("garbage", encoding="utf-8")
        os.utime(state, ns=(1, 1))  # older than the machine-wide one
        assert check(root).note is not None
        assert run_sync(root, "native", NAME, 12)["status"] == "success"
        assert ids(root, NAME) == sorted(AFTER_DOWNGRADE + [11, 12])

    def test_odd_work_folders_are_left_alone(self, tmp_path: Path) -> None:
        root = downgraded(tmp_path, "native")
        dot = root / ".dlt"
        (dot / "pipelines.replacing-notapid-x").mkdir()
        (dot / "pipelines.replacing-999999-file").write_text("x")
        target = tmp_path / "target"
        (target / "new" / NAME).mkdir(parents=True)
        (target / "old" / NAME).mkdir(parents=True)
        shutil.rmtree(project_folder(root))
        if sys.platform != "win32":
            (dot / "pipelines.replacing-999998-link").symlink_to(target)
        with patch("dango.utils.process.pid_alive", return_value=False):
            assert check(root) == type(check(root))()
        assert not project_folder(root).exists()  # nothing taken from a link or a file
        assert (target / "new" / NAME).is_dir()
        assert (dot / "pipelines.replacing-notapid-x").is_dir()

    def test_a_killed_copy_is_not_put_in_place_of_a_folder_a_restore_set_aside(
        self, tmp_path: Path
    ) -> None:
        """Killed during the copy (no old folder moved): never placed, only removed."""
        root = downgraded(tmp_path, "native")
        work = root / ".dlt" / "pipelines.replacing-999999-deadbeef"
        shutil.copytree(machine_folder(), work / "new" / NAME)
        project_folder(root).rename(project_folder(root).with_name(f"{NAME}.pre-restore-x"))
        with patch("dango.utils.process.pid_alive", return_value=False):
            assert check(root) == type(check(root))()
        assert not project_folder(root).exists()
        assert not work.exists()
