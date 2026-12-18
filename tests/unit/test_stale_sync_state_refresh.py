"""tests/unit/test_stale_sync_state_refresh.py

V3-1, N1 (PR-938-r2): a staged ``--full-refresh`` writes no state row into the warehouse, so after
it this project's saved position is not one the warehouse loaded until the next plain sync. When
dlt's machine-wide folder changed after it (another project's 1.0.14 sync, or a touch), the check
must not refuse a project that is current, or the remedy it names (another full refresh) repeats
the refusal. The refresh records what it saved (``dango_full_refresh.json``); the record counts
only while the warehouse loaded nothing after it and the folder still holds that state. Real dlt
pipelines and a real DuckDB under a throwaway HOME, both sync methods.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.factories.dlt_state_projects import entry, ids, isolate_home, project, run_sync
from tests.factories.empty_guard_runs import METHODS
from tests.factories.stale_state_runs import (
    AFTER_DOWNGRADE,
    NAME,
    REPO,
    check,
    kept_old_folders,
    legacy_sync,
    machine_folder,
    project_folder,
    upto,
)

pytestmark = pytest.mark.unit

RECORD = "dango_full_refresh.json"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def shared_source(tmp_path: Path, method: str) -> tuple[Path, Path]:
    """A09: project q (still on 1.0.14) made the machine-wide folder; p syncs on 1.0.15."""
    other = project(tmp_path, "q", entry(NAME))
    assert legacy_sync(other, method, 5)["status"] == "success"
    root = project(tmp_path, "p", entry(NAME))
    assert run_sync(root, method, NAME, 5)["status"] == "success"
    return root, other


def refreshed(root: Path, method: str, rows: int) -> None:
    result = run_sync(root, method, NAME, rows, full_refresh=True)
    assert result["status"] == "success", result.get("error")
    assert ids(root, NAME) == upto(rows)


@pytest.mark.parametrize("method", METHODS)
class TestAfterAFullRefresh:
    def test_another_projects_sync_does_not_refuse_it(self, tmp_path: Path, method: str) -> None:
        """The reviewer's h5 repro: refresh p, q's 1.0.14 writes the shared folder, p syncs."""
        root, other = shared_source(tmp_path, method)
        refreshed(root, method, 8)
        assert legacy_sync(other, method, 9)["status"] == "success"  # machine folder newer

        result = run_sync(root, method, NAME, 10)
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == upto(10)
        assert legacy_sync(other, method, 12)["status"] == "success"
        assert run_sync(root, method, NAME, 12)["status"] == "success"
        assert ids(root, NAME) == upto(12)

    def test_the_way_out_of_a_refusal_works_once(self, tmp_path: Path, method: str) -> None:
        """M1's refusal, its --full-refresh, then q syncs again: p's next plain sync runs (the
        loop the r2 head made: refused, refreshed, refused again)."""
        root, other = shared_source(tmp_path, method)
        assert run_sync(root, method, NAME, 8)["status"] == "success"
        assert legacy_sync(root, method, 10)["status"] == "success"  # downgrade, through q's
        assert ids(root, NAME) == AFTER_DOWNGRADE
        assert run_sync(root, method, NAME, 12)["error_type"] == "sync_state_stale"
        refreshed(root, method, 12)
        assert legacy_sync(other, method, 13)["status"] == "success"

        result = run_sync(root, method, NAME, 14)
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == upto(14)

    def test_its_own_old_machine_folder_is_not_copied_back(
        self, tmp_path: Path, method: str
    ) -> None:
        """Upgraded, then refreshed: the machine-wide folder still holds the position the
        warehouse's newest state row names (the refresh wrote none). Changed after the refresh
        (a touch, a 1.0.14 run that loaded nothing), it must not take the refresh's place."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5)["status"] == "success"
        refreshed(root, method, 8)  # the first 1.0.15 sync adopts, then reloads 1..8
        later = os.stat(project_folder(root) / "state.json").st_mtime + 5
        os.utime(machine_folder() / "state.json", (later, later))

        result = run_sync(root, method, NAME, 10)
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == upto(10)  # base and r2 copied 5 back in: 6..8 twice
        assert kept_old_folders(root) == []

    def test_a_downgrade_after_it_is_still_caught(self, tmp_path: Path, method: str) -> None:
        """The record must not cover a stale folder: 1.0.14 loads into this warehouse after the
        refresh (from its machine-wide 5), so the refresh's position is no longer current."""
        root = project(tmp_path, "p", entry(NAME))
        assert legacy_sync(root, method, 5)["status"] == "success"
        refreshed(root, method, 8)
        assert legacy_sync(root, method, 10)["status"] == "success"  # 6..10, 6..8 twice
        loaded = sorted(upto(10) + [6, 7, 8])
        assert ids(root, NAME) == loaded

        result = run_sync(root, method, NAME, 12)
        assert result["status"] == "success", result.get("error")
        assert ids(root, NAME) == sorted(loaded + [11, 12])  # continued from 10, not from 8
        assert len(kept_old_folders(root)) == 1

    def test_a_downgrade_through_another_projects_folder_after_it_is_refused(
        self, tmp_path: Path, method: str
    ) -> None:
        root, _other = shared_source(tmp_path, method)
        refreshed(root, method, 8)
        assert legacy_sync(root, method, 10)["status"] == "success"  # from q's 5: 6..10
        loaded = sorted(upto(10) + [6, 7, 8])

        refused = run_sync(root, method, NAME, 12)
        assert refused["error_type"] == "sync_state_stale", refused.get("error")
        assert ids(root, NAME) == loaded


class TestTheRecord:
    def test_it_is_written_by_the_refresh_and_removed_when_one_fails_to_save(
        self, tmp_path: Path
    ) -> None:
        root, _other = shared_source(tmp_path, "native")
        refreshed(root, "native", 8)
        record = json.loads((project_folder(root) / RECORD).read_text(encoding="utf-8"))
        state = json.loads((project_folder(root) / "state.json").read_text(encoding="utf-8"))
        assert record["state"] == state["_version_hash"]

        with patch(
            "dango.ingestion.dlt_runner.adopt_staged_state", side_effect=RuntimeError("no save")
        ):
            run_sync(root, "native", NAME, 9, full_refresh=True)
        assert not os.path.lexists(project_folder(root) / RECORD)  # never vouches for the old one

    def test_a_failure_to_write_it_does_not_fail_the_refresh(self, tmp_path: Path) -> None:
        root, _other = shared_source(tmp_path, "native")
        with patch(
            "dango.ingestion.stale_state.write_text_atomic", side_effect=OSError(28, "full")
        ):
            refreshed(root, "native", 8)
        assert not os.path.lexists(project_folder(root) / RECORD)

    def test_a_link_in_its_place_is_not_written_through(self, tmp_path: Path) -> None:
        if sys.platform == "win32":
            pytest.skip("POSIX links")
        root, _other = shared_source(tmp_path, "native")
        outside = tmp_path / "outside.json"
        outside.write_text("keep", encoding="utf-8")
        (project_folder(root) / RECORD).symlink_to(outside)
        refreshed(root, "native", 8)
        assert outside.read_text(encoding="utf-8") == "keep"
        assert not (project_folder(root) / RECORD).is_symlink()

    @pytest.mark.parametrize("step", ["before the swap", "after the save", "in the write"])
    def test_a_kill_at_each_step_never_traps_the_project(self, tmp_path: Path, step: str) -> None:
        """A kill before the record exists leaves the r2 behaviour (one refusal, one refresh);
        never a record that vouches for a position the warehouse does not hold."""
        root, other = shared_source(tmp_path, "native")
        assert run_sync(root, "native", NAME, 6)["status"] == "success"
        die = {
            "before the swap": "patch('dango.ingestion.dlt_runner.forget_full_refresh', side_effect=die)",
            "after the save": "patch('dango.ingestion.dlt_runner.record_full_refresh', side_effect=die)",
            "in the write": "patch('dango.ingestion.stale_state.write_text_atomic', side_effect=half)",
        }[step]
        probe = textwrap.dedent(
            f"""
            import os, sys
            sys.path.insert(0, {str(REPO)!r})
            from tests.factories.failure_injection import hard_kill
            from pathlib import Path
            from unittest.mock import patch
            from tests.factories.dlt_state_projects import run_sync
            def die(*a, **k):
                hard_kill(9)
            def half(path, text, **k):
                Path(str(path) + ".0123.tmp").write_text(text, encoding="utf-8")
                hard_kill(9)
            with {die}:
                run_sync(Path({str(root)!r}), "native", {NAME!r}, 8, full_refresh=True)
            hard_kill(0)
            """
        )
        utf8 = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}  # Windows cp1252
        done = subprocess.run(
            [sys.executable, "-c", probe], cwd=root, timeout=300, check=False, env=utf8
        )
        assert done.returncode == 9
        assert not os.path.lexists(project_folder(root) / RECORD)  # a .tmp left counts for nothing
        assert legacy_sync(other, "native", 9)["status"] == "success"
        result = run_sync(root, "native", NAME, 10)
        if result["status"] != "success":  # the swap committed without a record: one refusal
            assert result["error_type"] == "sync_state_stale"
            refreshed(root, "native", 10)
            assert legacy_sync(other, "native", 11)["status"] == "success"
            assert run_sync(root, "native", NAME, 10)["status"] == "success"
        assert ids(root, NAME) == upto(10)


HOSTILE = ["not json", "[]", "{}", "other state", "other load", "no load", "load a number"]
HOSTILE += ["state null", "huge", "link", "a folder"]


class TestARecordIsNeverTakenOnTrust:
    """Only the refresh's own record, for the state the folder holds and the warehouse's newest
    load, counts: any other value (hand-made, garbage, a link) leaves the r2 refusal."""

    def _after_refresh(self, tmp_path: Path) -> tuple[Path, dict[str, object]]:
        root, other = shared_source(tmp_path, "native")
        refreshed(root, "native", 8)
        assert legacy_sync(other, "native", 9)["status"] == "success"
        record = json.loads((project_folder(root) / RECORD).read_text(encoding="utf-8"))
        return root, record

    def test_the_refreshs_own_record_counts(self, tmp_path: Path) -> None:
        root, _record = self._after_refresh(tmp_path)
        assert check(root).refusal is None

    @pytest.mark.parametrize("variant", HOSTILE)
    def test_any_other_value_does_not(self, tmp_path: Path, variant: str) -> None:
        root, record = self._after_refresh(tmp_path)
        path = project_folder(root) / RECORD
        texts = {
            "not json": "not json",
            "[]": "[]",
            "{}": "{}",
            "other state": json.dumps({**record, "state": "x" + str(record["state"])}),
            "other load": json.dumps({**record, "load": "1700000000.000001"}),
            "no load": json.dumps({"state": record["state"]}),
            "load a number": json.dumps({**record, "load": 5}),
            "state null": json.dumps({**record, "state": None}),
            "huge": json.dumps(record) + " " * 5000,
        }
        path.unlink()
        if variant in texts:
            path.write_text(texts[variant], encoding="utf-8")
        elif variant == "link":
            if sys.platform == "win32":
                pytest.skip("POSIX links")
            real = tmp_path / "record.json"
            real.write_text(json.dumps(record), encoding="utf-8")
            path.symlink_to(real)
        else:
            path.mkdir()
        refused = check(root).refusal
        assert refused is not None and "--full-refresh" in refused


def test_no_position_anywhere_is_not_refused(tmp_path: Path) -> None:
    """N3 (mutant Y3): an unusable machine-wide folder, and no state of the pipeline in the
    warehouse (its dataset was dropped) nor any record: nothing to load twice, so no refusal."""
    from tests.factories.dlt_state_projects import drop_schema

    root, other = shared_source(tmp_path, "native")
    drop_schema(root, f"raw_{NAME}")
    assert (root / "data" / "warehouse.duckdb").exists()
    assert legacy_sync(other, "native", 6)["status"] == "success"  # q's folder, newer
    assert check(root).refusal is None
