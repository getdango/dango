"""tests/unit/test_local_restore_vs_sync.py

A local restore and a sync of the same project never run at once.
"""

from __future__ import annotations

import importlib
import re
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import dlt
import pytest
from click.testing import CliRunner

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import run_sync
from dango.ingestion.source_lock import source_sync_lock
from tests.factories.dlt_state_projects import (
    FIXTURE_MODULE,
    entry,
    isolate_home,
    pipelines_dir,
    write_sources,
)
from tests.factories.refresh_cursor_runs import events
from tests.factories.restore_stop_runs import MARKER, NAME, NEWER, prepare, rows, sync
from tests.factories.sync_holder import run_here, syncing_elsewhere

pytestmark = pytest.mark.unit

_LOCKS = ".dango/state/sync_locks"


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m", "", text))


def _restore(project: Path, archive: Path) -> Any:
    """`dango backup restore` through the real command, with all its checks."""
    from dango.cli.commands.local_backup import backup_group

    with patch("dango.cli.commands.local_backup.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    isolate_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)
    root = tmp_path / "project"
    prepare(root)  # archive of events 1..5, warehouse and state at 1..8
    return root


def _untouched(project: Path) -> None:
    assert rows(project) == list(range(1, NEWER + 1))
    assert (project / "notebooks" / "a.py").read_text(encoding="utf-8") == "newer"
    assert (pipelines_dir(project) / NAME / "state.json").is_file()
    assert not list(pipelines_dir(project).glob(f"{NAME}.pre-restore-*"))
    assert not (project / MARKER).exists()
    assert not list((project / ".dango" / "backups").glob("*"))


def _refused_for(result: Any, name: str) -> None:
    output = _plain(result.output)
    assert result.exit_code == 1, output
    assert f"A sync of '{name}'" in output and "is running" in output, output
    assert "Nothing was restored." in output, output


def test_a_restore_during_a_sync_changes_nothing_and_no_row_is_skipped(project: Path) -> None:
    """The restore runs while the sync is fetching rows, before it holds the dbt lock."""
    during: list[Any] = []

    def on_row(i: int) -> None:
        if i == 1 and not during:
            during.append(_restore(project, project / "older.tar.gz"))

    @dlt.source(name=NAME)
    def _src() -> Any:
        yield events(NEWER + 3, on_row=on_row)

    config = DataSource(
        name=NAME, type=SourceType.DLT_NATIVE, dlt_native=DltNativeConfig(**FIXTURE_MODULE)
    )
    module = types.SimpleNamespace(make=_src)
    real_import = importlib.import_module

    def _import(name: str, *args: Any, **kwargs: Any) -> Any:
        return module if name == "fixture_module" else real_import(name, *args, **kwargs)

    with (
        patch("dango.ingestion.dlt_runner.importlib.import_module", side_effect=_import),
        patch("dango.transformation.generator.DbtModelGenerator", MagicMock()),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        summary = run_sync(project, [config], skip_dbt=True)

    _refused_for(during[0], NAME)
    assert (project / "notebooks" / "a.py").read_text(encoding="utf-8") == "newer"
    assert not (project / MARKER).exists()
    assert not list((project / ".dango" / "backups").glob("*"))
    assert not list(pipelines_dir(project).glob(f"{NAME}.pre-restore-*"))
    assert summary["success_sources"] == [NAME], summary
    assert rows(project) == list(range(1, NEWER + 4))
    assert sync(project, NEWER + 3)["status"] == "success"
    assert rows(project) == list(range(1, NEWER + 4))


@pytest.mark.parametrize("name", [NAME, "removed_since"])
def test_a_source_syncing_in_another_process_refuses_the_restore(project: Path, name: str) -> None:
    """``removed_since`` is not in sources.yml: only its lock file is left to find it by."""
    with syncing_elsewhere(project, name) as holder:
        # the dbt lock is not even tried: that would get in the way of the sync's own load
        with patch("dango.utils.dbt_lock.dbt_lock") as dbt_lock:
            result = _restore(project, project / "older.tar.gz")
        dbt_lock.assert_not_called()
        _refused_for(result, name)
        assert f"process {holder.pid}," in _plain(result.output)
        _untouched(project)
    result = _restore(project, project / "older.tar.gz")
    assert result.exit_code == 0, result.output


def test_an_unreadable_sources_file_still_finds_a_running_sync(project: Path) -> None:
    (project / ".dango" / "sources.yml").write_text("sources: [not valid", encoding="utf-8")
    with syncing_elsewhere(project, NAME):
        _refused_for(_restore(project, project / "older.tar.gz"), NAME)


def test_a_refused_restore_keeps_no_lock(project: Path) -> None:
    write_sources(project, entry("aa"), entry(NAME), entry("zz"))
    with syncing_elsewhere(project, NAME):
        assert _restore(project, project / "older.tar.gz").exit_code == 1
        for name in ("aa", "zz"):
            with source_sync_lock(project, name) as busy:
                assert busy is None


@contextmanager
def _during_the_restore(probe: Any) -> Iterator[None]:
    """Call *probe* at the safety backup and at every file the restore writes."""
    import dango.cli.commands.local_backup as local_backup

    real_backup = local_backup._create_safety_backup
    real_write = local_backup._write_streamed

    def backup(*args: Any) -> Any:
        probe()
        return real_backup(*args)

    def write(*args: Any) -> Any:
        probe()
        return real_write(*args)

    with (
        patch.object(local_backup, "_create_safety_backup", backup),
        patch.object(local_backup, "_write_streamed", write),
    ):
        yield


def test_every_source_is_locked_for_the_whole_restore_and_released_after(project: Path) -> None:
    write_sources(project, entry(NAME), entry("never_synced"))
    seen: list[str] = []

    def probe() -> None:
        summary, loaded = run_here(project, "never_synced", NAME)
        assert loaded == []
        seen.extend(f["error"] for f in summary["failed_sources"])

    with _during_the_restore(probe):
        result = _restore(project, project / "older.tar.gz")
    assert result.exit_code == 0, result.output
    assert len(seen) >= 8, seen  # both sources, at the safety backup and at each of 3 files
    for error in seen:
        assert "a restore of this project is running" in error, error
        assert "Nothing was loaded or changed" in error, error
    for holder in (project / _LOCKS).glob("*.holder.json"):
        assert "restore" not in holder.read_text(encoding="utf-8")
    for name in ("never_synced", NAME):
        with source_sync_lock(project, name) as busy:
            assert busy is None


def test_a_failed_restore_releases_the_sources(project: Path) -> None:
    (project / "notebooks" / "a.py").unlink()
    (project / "notebooks" / "a.py").mkdir()  # a directory where the archive has a file
    assert _restore(project, project / "older.tar.gz").exit_code == 1
    with source_sync_lock(project, NAME) as busy:
        assert busy is None


def test_two_spellings_of_a_name_do_not_make_the_restore_refuse_itself(project: Path) -> None:
    """On macOS and Windows ``source_Ev.lock`` and ``source_ev.lock`` are one file."""
    (project / _LOCKS).mkdir(parents=True, exist_ok=True)
    (project / _LOCKS / f"source_{NAME.upper()}.lock").touch()
    result = _restore(project, project / "older.tar.gz")
    assert result.exit_code == 0, result.output


def test_a_second_restore_is_told_that_a_restore_is_running(project: Path) -> None:
    during: list[Any] = []

    def probe() -> None:
        if not during:
            during.append(_restore(project, project / "older.tar.gz"))

    with _during_the_restore(probe):
        assert _restore(project, project / "older.tar.gz").exit_code == 0
    output = _plain(during[0].output)
    assert during[0].exit_code == 1, output
    assert (
        "Another restore of this project is running" in output and "Nothing was restored." in output
    )
