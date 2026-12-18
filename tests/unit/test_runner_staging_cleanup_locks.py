"""tests/unit/test_runner_staging_cleanup_locks.py

The end-of-sync staging cleanup runs only under the dbt lock and the sync lock of each source.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from dango.ingestion import staging_cleanup
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.source_lock import source_sync_lock
from dango.utils.dbt_lock import DbtLock, DbtLockError
from tests.factories.custom_dataset_projects import tables_by_schema
from tests.factories.dlt_state_projects import isolate_home, project
from tests.factories.full_refresh_runs import entry_of, source_of, sync_all

pytestmark = pytest.mark.unit

METHOD = "dlt_native"


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


@pytest.fixture
def held() -> Iterator[ExitStack]:
    """Locks a test takes on behalf of "another sync"; released at the end of the test."""
    with ExitStack() as stack:
        yield stack


def merge_sync(root: Path, *names: str) -> dict[str, Any]:
    return sync_all(root, [source_of(METHOD, n) for n in names], disposition="merge")


def test_the_staging_of_a_source_another_sync_is_running_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: ExitStack
) -> None:
    """Source `a` synced; while `b` syncs, another sync of `a` starts and takes `a`'s lock."""
    root = project(tmp_path, "p", entry_of(METHOD, "a"), entry_of(METHOD, "b"))
    real = DltPipelineRunner.run_source

    def run_source(self: DltPipelineRunner, config: Any, *args: Any, **kwargs: Any) -> Any:
        if config.name == "b":
            assert held.enter_context(source_sync_lock(root, "a")) is None
        return real(self, config, *args, **kwargs)

    monkeypatch.setattr(DltPipelineRunner, "run_source", run_source)

    summary = merge_sync(root, "a", "b")

    assert summary["success_sources"] == ["a", "b"], summary
    schemas = tables_by_schema(root)
    assert "_dlt_version" in schemas["raw_a_staging"]
    assert "raw_b_staging" not in schemas


def test_the_cleanup_holds_the_dbt_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = project(tmp_path, "p", entry_of(METHOD, "a"))
    seen: list[bool] = []
    real = staging_cleanup._drop_if_merge_staging

    def drop(connection: Any, schema: str) -> bool:
        probe = DbtLock(root, source="test", operation="probe")
        try:
            probe.acquire(timeout=0)
        except DbtLockError:
            seen.append(True)
        else:
            probe.release()
            seen.append(False)
        return real(connection, schema)

    monkeypatch.setattr(staging_cleanup, "_drop_if_merge_staging", drop)

    assert merge_sync(root, "a")["success_sources"] == ["a"]

    assert seen == [True]
    assert "raw_a_staging" not in tables_by_schema(root)


def test_a_busy_dbt_lock_keeps_the_staging_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: ExitStack
) -> None:
    """Another writer holds the dbt lock when the cleanup starts: nothing is dropped, no wait."""
    root = project(tmp_path, "p", entry_of(METHOD, "a"))
    real_run_source = DltPipelineRunner.run_source

    def run_source(self: DltPipelineRunner, config: Any, *args: Any, **kwargs: Any) -> Any:
        result = real_run_source(self, config, *args, **kwargs)
        lock = DbtLock(root, source="test", operation="another writer")
        lock.acquire(timeout=0)
        held.callback(lock.release)
        return result

    monkeypatch.setattr(DltPipelineRunner, "run_source", run_source)

    assert merge_sync(root, "a")["success_sources"] == ["a"]

    assert "_dlt_version" in tables_by_schema(root)["raw_a_staging"]
