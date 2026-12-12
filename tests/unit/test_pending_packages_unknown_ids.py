"""tests/unit/test_pending_packages_unknown_ids.py

When dlt cannot say which packages an extract attempt made (it raised outside dlt's own try, then
the retry succeeded), "unknown" must not count as "made nothing": putting the old state back while
the package stays would load the same append rows twice. Real dlt and DuckDB, both sync methods.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.ingestion import dlt_runner
from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE, DltPipelineRunner
from tests.factories.empty_guard_runs import METHODS, extract_setup_fails_once, ids, sync

pytestmark = pytest.mark.unit

NAME = "wr"
_real_normalize = dlt.Pipeline.normalize


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))
    monkeypatch.setattr(dlt_runner.time, "sleep", lambda _s: None)


def shop(dims: list[int], facts: int = 3, flaky: list[int] | None = None) -> Any:
    """`dims` (replace) and `facts` (append, incremental); *flaky* fails `facts` once."""

    @dlt.resource(name="dims", write_disposition="replace")
    def _dims() -> Any:
        yield from ({"id": i} for i in dims)

    @dlt.resource(name="facts", write_disposition="append")
    def _facts(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        if flaky is not None and not flaky:
            flaky.append(1)
            raise ConnectionError("transient source error")
        yield from ({"id": i} for i in range(1, facts + 1))

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [_dims, _facts]

    return _src()


def pending() -> list[str]:
    pipeline = dlt.attach(NAME)
    return sorted(
        [*pipeline.list_extracted_load_packages(), *pipeline.list_normalized_load_packages()]
    )


def state_save_fails_once() -> Any:
    """dlt saves `state.json` after it committed the package: that save raises once."""
    real = dlt.Pipeline._save_state
    calls: list[int] = []

    def save(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not calls:
            calls.append(1)
            raise PermissionError("state.json locked")
        return real(self, *args, **kwargs)

    return patch.object(dlt.Pipeline, "_save_state", save)


def seeded(tmp_path: Any, method: str) -> DltPipelineRunner:
    runner = DltPipelineRunner(tmp_path)
    assert sync(runner, method, NAME, shop([1, 2, 3]))["status"] == "success"
    return runner


def next_sync_loads_each_row_once(runner: DltPipelineRunner, method: str) -> None:
    result = sync(runner, method, NAME, shop([7, 8], facts=6))
    assert result["status"] == "success", result.get("error")
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6]
    assert ids(runner, NAME, "dims") == [7, 8]


@pytest.mark.parametrize("method", METHODS)
def test_unknown_ids_then_refused(tmp_path: Any, method: str) -> None:
    runner = seeded(tmp_path, method)
    with extract_setup_fails_once():
        result = sync(runner, method, NAME, shop([], facts=5))  # facts 4 and 5 are new
    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    next_sync_loads_each_row_once(runner, method)


@pytest.mark.parametrize("method", METHODS)
def test_unknown_ids_then_the_load_fails(tmp_path: Any, method: str) -> None:
    runner = seeded(tmp_path, method)
    with (
        extract_setup_fails_once(),
        patch.object(dlt.Pipeline, "load", side_effect=RuntimeError("boom before load")),
        pytest.raises(Exception, match="boom before load"),
    ):
        sync(runner, method, NAME, shop([4, 5], facts=5))
    next_sync_loads_each_row_once(runner, method)


@pytest.mark.parametrize("method", METHODS)
def test_unknown_ids_after_the_commit_then_refused(tmp_path: Any, method: str) -> None:
    runner = seeded(tmp_path, method)
    with state_save_fails_once():
        result = sync(runner, method, NAME, shop([], facts=5))
    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    next_sync_loads_each_row_once(runner, method)


@pytest.mark.parametrize("method", METHODS)
def test_control_known_ids_then_the_load_fails(tmp_path: Any, method: str) -> None:
    runner = seeded(tmp_path, method)
    with (
        patch.object(dlt.Pipeline, "load", side_effect=RuntimeError("boom before load")),
        pytest.raises(Exception, match="boom before load"),
    ):
        sync(runner, method, NAME, shop([4, 5], facts=5))
    next_sync_loads_each_row_once(runner, method)


@pytest.mark.parametrize("method", METHODS)
def test_an_older_package_stays_when_a_source_error_is_retried_then_refused(
    tmp_path: Any, method: str
) -> None:
    """Older package (Ctrl+C after normalize, facts 4-5); this run: a dlt source error, a retry,
    then a refusal. The older package stays, and each row loads once."""
    runner = seeded(tmp_path, method)

    def interrupted(self: Any, *args: Any, **kwargs: Any) -> Any:
        _real_normalize(self, *args, **kwargs)
        raise KeyboardInterrupt

    with patch.object(dlt.Pipeline, "normalize", interrupted):
        assert sync(runner, method, NAME, shop([4], facts=5))["status"] == "interrupted"
    older = pending()
    assert len(older) == 1
    flaky: list[int] = []

    result = sync(runner, method, NAME, shop([], facts=6, flaky=flaky))

    assert flaky == [1]
    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    assert pending() == older
    later = sync(runner, method, NAME, shop([7, 8], facts=7))
    assert later["status"] == "success", later.get("error")
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6, 7]
    assert ids(runner, NAME, "dims") == [7, 8]


def older_package(runner: DltPipelineRunner, method: str) -> list[str]:
    """Ctrl+C right after normalize leaves an older package (facts 4 and 5) waiting."""

    def interrupted(self: Any, *args: Any, **kwargs: Any) -> Any:
        _real_normalize(self, *args, **kwargs)
        raise KeyboardInterrupt

    with patch.object(dlt.Pipeline, "normalize", interrupted):
        assert sync(runner, method, NAME, shop([4], facts=5))["status"] == "interrupted"
    older = pending()
    assert len(older) == 1
    return older


@pytest.mark.parametrize("method", METHODS)
def test_an_older_package_stays_when_ids_are_unknown_then_refused(
    tmp_path: Any, method: str
) -> None:
    """The listing that stands in for unknown ids counts only what appeared since the extract
    began: the older package is not this run's and must not be dropped."""
    runner = seeded(tmp_path, method)
    older = older_package(runner, method)

    with extract_setup_fails_once():
        result = sync(runner, method, NAME, shop([], facts=6))

    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    assert pending() == older
    later = sync(runner, method, NAME, shop([7, 8], facts=7))
    assert later["status"] == "success", later.get("error")
    assert ids(runner, NAME, "facts") == [1, 2, 3, 4, 5, 6, 7]


@pytest.mark.parametrize("method", METHODS)
def test_unknown_ids_and_no_listing_keep_the_package_and_the_state(
    tmp_path: Any, method: str
) -> None:
    """Ids unknown and the listing fails too: nothing is dropped and the new state stays."""
    runner = seeded(tmp_path, method)
    with (
        extract_setup_fails_once(),
        patch.object(dlt_runner, "_listed", return_value=None),
    ):
        result = sync(runner, method, NAME, shop([], facts=5))

    assert result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE, result
    assert len(pending()) == 1
    next_sync_loads_each_row_once(runner, method)
