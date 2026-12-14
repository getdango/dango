"""tests/unit/test_aborted_load_after_commit_record.py

N7 records (`aborted_load.CommittedWrites`, `combine()`, the `after_commit` refusal text) and the
runner's failure handling with an aborted package beside committed ones. The real-dlt runs are in
test_aborted_load_after_commit.py.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import dango.ingestion.dlt_runner as runner_module
from dango.ingestion import aborted_load
from dango.ingestion.aborted_load import MARKER, AbortedLoad, CommittedWrites
from dango.ingestion.dlt_runner import DltPipelineRunner

pytestmark = pytest.mark.unit

NAME = "ev"


def test_the_text_says_nothing_is_missing(tmp_path: Path) -> None:
    record = AbortedLoad(("1.5",), ("events",), (), True, after_commit=True)
    aborted_load.write_marker(tmp_path, record)
    text = " ".join(str(aborted_load.refusal_text("ev", tmp_path)).split())
    assert "failed after its load was written to the warehouse" in text
    assert "position from before that sync was put back" in text
    assert "failed for good" not in text and "without all of its rows" not in text
    assert "table events then holds the rows of load 1.5 twice (no row is missing)" in text

    shared = " ".join(str(aborted_load.refusal_text("ev", tmp_path, ["other"])).split())
    assert "failed after its load was written to the warehouse" in shared
    assert "source 'other' uses too" in shared


def test_a_marker_from_1_0_15_b05_reads_as_before(tmp_path: Path) -> None:
    """A stop written before this change (no ``after_commit``) keeps the aborted-load text."""
    aborted_load.write_marker(tmp_path, AbortedLoad(("1.5",), ("events",), ("items",), True))
    content = aborted_load.read_marker(tmp_path)
    assert content is not None
    content.pop("after_commit", None)
    (tmp_path / MARKER).write_text(json.dumps(content), encoding="utf-8")
    text = " ".join(str(aborted_load.refusal_text("ev", tmp_path)).split())
    assert "failed for good after part of it was written" in text


def _package(load_id: str, state: str, jobs: dict[str, list[str]], tables: dict[str, Any]) -> Any:

    def job(table: str) -> Any:
        return SimpleNamespace(job_file_info=SimpleNamespace(table_name=table))

    return SimpleNamespace(
        load_id=load_id,
        state=state,
        jobs={k: [job(t) for t in v] for k, v in jobs.items()},
        schema=SimpleNamespace(tables=tables),
    )


def test_what_a_run_committed_is_recorded() -> None:

    tables = {
        "events": {"name": "events", "write_disposition": "append", "columns": {}},
        "keyed": {
            "name": "keyed",
            "write_disposition": "merge",
            "columns": {"id": {"name": "id", "data_type": "bigint", "primary_key": True}},
        },
    }
    writes = CommittedWrites()
    committed = _package("1.1", "loaded", {"completed_jobs": ["events", "keyed"]}, tables)
    writes.loaded(SimpleNamespace(load_packages=[committed]))

    class NoPackages:
        def get_load_package_info(self, load_id: str) -> Any:
            raise FileNotFoundError(load_id)

    record = writes.record(NoPackages(), frozenset({"1.1", "1.2"}))
    assert record == AbortedLoad(("1.1",), ("events",), (), True, after_commit=True)
    assert writes.record(NoPackages(), frozenset({"1.2"})) is None  # not this run's commit
    assert writes.record(NoPackages(), None) == record  # unknown ids: every commit of the run

    only_keyed = CommittedWrites()
    only_keyed.loaded(SimpleNamespace(load_packages=[_package("2.1", "loaded", {}, tables)]))
    assert only_keyed.record(NoPackages(), frozenset({"2.1"})) is None  # exact re-read

    unreadable = CommittedWrites()
    unreadable.loaded(
        SimpleNamespace(load_packages=[SimpleNamespace(load_id="3.1", state="loaded")])
    )
    found = unreadable.record(NoPackages(), frozenset({"3.1"}))
    assert found is not None and found.load_ids == ("3.1",) and found.doubled == ()


def test_an_aborted_load_and_committed_packages_make_one_record() -> None:
    aborted = AbortedLoad(("1.2",), ("log",), ("items",), True)
    committed = AbortedLoad(("1.1",), ("events",), (), True, after_commit=True)
    both = aborted_load.combine(aborted, committed)
    assert both == AbortedLoad(("1.1", "1.2"), ("events", "log"), ("items",), True, False)
    assert aborted_load.combine(None, committed) is committed
    assert aborted_load.combine(aborted, None) is aborted


@pytest.mark.parametrize("positions", ["moved", "unchanged"])
def test_an_aborted_package_beside_a_committed_one_keeps_the_stop(
    tmp_path: Path, positions: str
) -> None:
    """The aborted package alone would make the put-back exact (only a keyed merge table was
    written), but another package of this run committed append rows: the stop stays and names it,
    unless the put-back changes no saved position (then those rows are not read again)."""

    keyed = {
        "keyed": {
            "name": "keyed",
            "write_disposition": "merge",
            "columns": {"id": {"name": "id", "data_type": "bigint", "primary_key": True}},
        }
    }
    appended = {"events": {"name": "events", "write_disposition": "append", "columns": {}}}
    runner = DltPipelineRunner(tmp_path)
    runner._run_writes = CommittedWrites()
    committed = _package("1.1", "loaded", {"completed_jobs": ["events"]}, appended)
    runner._run_writes.loaded(SimpleNamespace(load_packages=[committed]))
    aborted = _package("1.2", "aborted", {"completed_jobs": ["keyed"]}, keyed)
    folder = runner._pipeline_dir(NAME)
    folder.mkdir(parents=True)
    backup = folder.parent / f"{NAME}_backup_20261214_120000"
    backup.mkdir()
    old = {"sources": {NAME: {"resources": {"events": {"last": 3}}}}}
    new = old if positions == "unchanged" else {"sources": {NAME: {"resources": {}}}}
    (backup / "state.json").write_text(json.dumps(old), encoding="utf-8")
    (folder / "state.json").write_text(json.dumps(new), encoding="utf-8")

    class Pipeline:
        def get_load_package_info(self, load_id: str) -> Any:
            raise FileNotFoundError(load_id)

    with (
        patch.object(runner_module, "aborted_packages", return_value=[aborted]),
        patch.object(DltPipelineRunner, "_keep_state_for_new_package", return_value=False),
        patch.object(DltPipelineRunner, "_restore_dlt_state", return_value=True),
    ):
        runner._after_failed_run(
            Pipeline(), NAME, NAME, backup, frozenset({"1.1", "1.2"}), (None,), "restoring"
        )
    content = aborted_load.read_marker(folder)
    if positions == "unchanged":
        assert content is None  # the aborted package's own put-back is exact: its stop goes
        return
    assert content is not None
    assert content["load_ids"] == ["1.1"] and content["doubled"] == ["events"]
    assert content["after_commit"] is True and content["missing"] == []


def test_a_committed_package_known_only_from_disk() -> None:
    """dlt deleted its job files: every table of its schema that a re-read adds to counts."""
    tables = {
        "_dlt_loads": {"name": "_dlt_loads", "write_disposition": "skip", "columns": {}},
        "events": {"name": "events", "write_disposition": "append", "columns": {}},
        "lookup": {"name": "lookup", "write_disposition": "replace", "columns": {}},
    }

    class Pipeline:
        def get_load_package_info(self, load_id: str) -> Any:
            state = "loaded" if load_id == "1.1" else "normalized"
            return _package(load_id, state, {"completed_jobs": []}, tables)

    record = CommittedWrites().record(Pipeline(), frozenset({"1.1", "1.2"}))
    assert record == AbortedLoad(("1.1",), ("events",), (), True, after_commit=True)
