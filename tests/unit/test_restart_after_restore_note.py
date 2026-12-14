"""tests/unit/test_restart_after_restore_note.py

B04: a restore always sets the saved position aside (it may be newer than the restored
warehouse), and the next plain sync starts over, so append tables get rows the warehouse already
holds a second time. The sync is
not refused (giving the newer position back would skip the rows loaded since the backup), but it
must say so when it runs, also in the activity log. Real `dango backup restore`, real dlt pipelines
against a local DuckDB.
"""

from __future__ import annotations

import json
import shutil
import tarfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.missing_state import restart_after_restore_note
from tests.factories.empty_guard_runs import METHODS, sync
from tests.factories.refresh_cursor_runs import events

pytestmark = pytest.mark.unit

_SOURCES = (
    "version: '1.0'\nsources:\n  - name: ev\n    type: csv\n    csv:\n"
    "      directory: data/uploads\n"
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".dango").mkdir(parents=True)
    (root / ".dango" / "sources.yml").write_text(_SOURCES, encoding="utf-8")
    (root / "data").mkdir()
    return root


def _backup(tmp_path: Path, runner: DltPipelineRunner) -> Path:
    content = tmp_path / "content" / "backup-20260101-000000"
    (content / "data").mkdir(parents=True)
    shutil.copy2(runner.duckdb_path, content / "data" / "warehouse.duckdb")
    (content / ".dango").mkdir()
    (content / ".dango" / "sources.yml").write_text(_SOURCES, encoding="utf-8")
    archive = tmp_path / "backup-20260101-000000.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(str(content), arcname=content.name)
    return archive


def _restore(root: Path, archive: Path) -> None:
    from dango.cli.commands.local_backup import backup_group

    with patch("dango.cli.commands.local_backup.require_project_context", return_value=root):
        result = CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": root}
        )
    assert result.exit_code == 0, result.output


def _activity(root: Path) -> list[dict[str, Any]]:
    path = root / ".dango" / "logs" / "activity.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _restored(tmp_path: Path, method: str) -> DltPipelineRunner:
    """Backup after 4 rows, sync 6, restore the backup: the 6-row position is set aside."""
    root = _project(tmp_path)
    runner = DltPipelineRunner(root)
    assert sync(runner, method, "ev", events(4))["status"] == "success"
    archive = _backup(tmp_path, runner)
    assert sync(runner, method, "ev", events(6))["status"] == "success"
    _restore(root, archive)
    return runner


@pytest.mark.parametrize("method", METHODS)
def test_the_sync_after_a_restore_says_it_starts_over(
    tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _restored(tmp_path, method)
    capsys.readouterr()
    assert sync(runner, method, "ev", events(8))["status"] == "success"
    out = " ".join(capsys.readouterr().out.split())
    assert "'ev' is starting from the beginning: a restore set its saved sync position aside" in out
    assert "a second time; nothing is deleted" in out
    assert "FROM raw_ev.<table> GROUP BY <key> HAVING COUNT(*) > 1" in out
    assert "`dango sync ev --full-refresh` reloads it cleanly" in out
    logged = [e for e in _activity(runner.project_root) if "starting from the beginning" in str(e)]
    assert logged and logged[0]["level"] == "warning"


@pytest.mark.parametrize("method", METHODS)
def test_it_says_so_once(tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]) -> None:
    """The sync saves a new position: the one after it is a plain sync again."""
    runner = _restored(tmp_path, method)
    assert sync(runner, method, "ev", events(8))["status"] == "success"
    capsys.readouterr()
    assert sync(runner, method, "ev", events(9))["status"] == "success"
    assert "starting from the beginning" not in capsys.readouterr().out


@pytest.mark.parametrize("method", METHODS)
def test_a_full_refresh_after_a_restore_says_nothing(
    tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = _restored(tmp_path, method)
    capsys.readouterr()
    assert sync(runner, method, "ev", events(8), full_refresh=True)["status"] == "success"
    assert "starting from the beginning" not in capsys.readouterr().out


def test_no_note_without_a_restore(tmp_path: Path) -> None:
    """A folder that was simply deleted is refused instead (#922); this note is restore-only."""
    root = _project(tmp_path)
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "ev", events(4))["status"] == "success"
    shutil.rmtree(root / ".dlt" / "pipelines" / "ev")
    from dango.config.loader import ConfigLoader

    cfg = ConfigLoader(root).load_sources_config().sources[0]
    assert restart_after_restore_note(root, cfg, "ev", runner.duckdb_path, events(5), False) is None


def test_a_server_restore_folder_counts(tmp_path: Path) -> None:
    """A server restore renames the whole pipelines folder: ``pipelines.pre-restore-<stamp>``."""
    root = _project(tmp_path)
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "ev", events(4))["status"] == "success"
    pipelines = root / ".dlt" / "pipelines"
    pipelines.rename(root / ".dlt" / "pipelines.pre-restore-20260101-000000")
    from dango.config.loader import ConfigLoader

    cfg = ConfigLoader(root).load_sources_config().sources[0]
    note = restart_after_restore_note(root, cfg, "ev", runner.duckdb_path, events(5), False)
    assert note is not None
    assert "(pipelines.pre-restore-20260101-000000/ev)" in note


def test_a_source_that_cannot_load_a_row_twice_gets_no_note(tmp_path: Path) -> None:
    """Every table replaced (or merged on a key): starting over stores nothing twice."""
    import dlt

    root = _project(tmp_path)
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "ev", events(4))["status"] == "success"
    pipelines = root / ".dlt" / "pipelines"
    (pipelines / "ev").rename(pipelines / "ev.pre-restore-20260101-000000")
    from dango.config.loader import ConfigLoader

    @dlt.resource(name="events", write_disposition="replace")
    def replaced() -> Any:
        yield {"id": 1}

    @dlt.source(name="ev")
    def src() -> Any:
        return replaced

    cfg = ConfigLoader(root).load_sources_config().sources[0]
    assert restart_after_restore_note(root, cfg, "ev", runner.duckdb_path, src(), False) is None
    assert restart_after_restore_note(root, cfg, "ev", runner.duckdb_path, events(5), False)


def test_a_warehouse_without_this_sources_data_gets_no_note(tmp_path: Path) -> None:
    """Nothing to load twice: the note's "rows the restored warehouse already holds" is false."""
    import duckdb

    root = _project(tmp_path)
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "ev", events(4))["status"] == "success"
    pipelines = root / ".dlt" / "pipelines"
    (pipelines / "ev").rename(pipelines / "ev.pre-restore-20260101-000000")
    con = duckdb.connect(str(runner.duckdb_path))
    try:
        con.execute("DROP SCHEMA raw_ev CASCADE")
    finally:
        con.close()
    from dango.config.loader import ConfigLoader

    cfg = ConfigLoader(root).load_sources_config().sources[0]
    assert restart_after_restore_note(root, cfg, "ev", runner.duckdb_path, events(5), False) is None


def test_the_note_never_claims_the_position_was_newer(tmp_path: Path) -> None:
    """A restore right after its backup still sets the position aside; the note must hold then."""
    root = _project(tmp_path)
    runner = DltPipelineRunner(root)
    assert sync(runner, "native", "ev", events(4))["status"] == "success"
    _restore(root, _backup(tmp_path, runner))
    from dango.config.loader import ConfigLoader

    cfg = ConfigLoader(root).load_sources_config().sources[0]
    note = restart_after_restore_note(root, cfg, "ev", runner.duckdb_path, events(5), False) or ""
    assert "a restore always does, since that position may be newer" in note
    assert "because it was newer" not in note
