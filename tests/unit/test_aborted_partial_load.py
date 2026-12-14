"""tests/unit/test_aborted_partial_load.py

B05: a load where one table's job fails terminally after another table's rows were committed. dlt
aborts the package and never retries it, so no saved position is right for a plain sync: the old one
stores the committed rows twice (once more on every failing retry), the new one skips the rows that
did not load. The runner records it and refuses plain syncs until a full refresh. Real dlt, real
DuckDB, both sync methods.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import PropertyMock, patch

import dlt
import duckdb
import pytest
from dlt.pipeline.pipeline import Pipeline

from dango.ingestion import aborted_load
from dango.ingestion.aborted_load import ABORTED_LOAD_ERROR_TYPE, MARKER, AbortedLoad
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.run_packages import RunLoadIds
from tests.factories import failure_cases as fc
from tests.factories.empty_guard_runs import METHODS
from tests.factories.empty_guard_runs import sync as sync_method

pytestmark = pytest.mark.unit

NAME = "ev"
SCHEMA = f"raw_{NAME}"


def _source(n: int, *, bad: bool = False, a_merge: bool = False) -> Any:
    """`a` and `b`, each incremental on `u`; with *bad*, b's last row breaks b's CHECK (x >= 0)."""
    a_hints: dict[str, Any] = (
        {"write_disposition": "merge", "primary_key": "id"}
        if a_merge
        else {"write_disposition": "append"}
    )

    @dlt.resource(name="a", **a_hints)
    def a(u: Any = dlt.sources.incremental("u", initial_value=0)) -> Any:
        yield from ({"id": i, "u": i} for i in range(1, n + 1))

    @dlt.resource(name="b", write_disposition="append", columns={"x": {"data_type": "bigint"}})
    def b(u: Any = dlt.sources.incremental("u", initial_value=0)) -> Any:
        yield from ({"id": i, "u": i, "x": -1 if bad and i == n else i} for i in range(1, n + 1))

    @dlt.source(name=NAME)
    def src() -> Any:
        return a, b

    return src()


def _sync(project: Path, method: str, n: int, **kwargs: Any) -> dict[str, Any]:
    bad = kwargs.pop("bad", False)
    a_merge = kwargs.pop("a_merge", False)
    with fc.in_project(project):
        runner = DltPipelineRunner(project)
        return sync_method(runner, method, NAME, _source(n, bad=bad, a_merge=a_merge), **kwargs)


def _failing_sync(project: Path, method: str, n: int, **kwargs: Any) -> None:
    """A sync whose load aborts (b's row breaks its CHECK): the runner re-raises dlt's error."""
    with pytest.raises(Exception, match="failed terminally"):
        _sync(project, method, n, bad=True, **kwargs)


def _ids(project: Path, table: str) -> list[int]:
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return sorted(r[0] for r in con.execute(f'SELECT id FROM "{SCHEMA}"."{table}"').fetchall())
    finally:
        con.close()


def _check_b(project: Path) -> None:
    """Give table b a CHECK (x >= 0): a row with x < 0 then fails terminally at load time."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"))
    try:
        cols = con.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = ? AND table_name = 'b' ORDER BY ordinal_position",
            [SCHEMA],
        ).fetchall()
        con.execute(f'CREATE TABLE "{SCHEMA}".b_copy AS SELECT * FROM "{SCHEMA}".b')
        con.execute(f'DROP TABLE "{SCHEMA}".b')
        defs = ", ".join(f'"{c}" {t}' + (" CHECK (x >= 0)" if c == "x" else "") for c, t in cols)
        con.execute(f'CREATE TABLE "{SCHEMA}".b ({defs})')
        con.execute(f'INSERT INTO "{SCHEMA}".b SELECT * FROM "{SCHEMA}".b_copy')
        con.execute(f'DROP TABLE "{SCHEMA}".b_copy')
    finally:
        con.close()


def _marker(project: Path) -> Path:
    with fc.in_project(project):
        return DltPipelineRunner(project)._pipeline_dir(NAME) / MARKER


def _prepared(tmp_path: Path, method: str, **kwargs: Any) -> Path:
    project = fc.new_project(tmp_path / "project")
    assert _sync(project, method, 3, **kwargs)["status"] == "success"
    _check_b(project)
    return project


@pytest.mark.parametrize("method", METHODS)
def test_plain_syncs_stop_and_full_refresh_repairs(tmp_path: Path, method: str) -> None:
    project = _prepared(tmp_path, method)
    _failing_sync(project, method, 5)
    assert _ids(project, "a") == [1, 2, 3, 4, 5]  # committed before b failed
    assert _ids(project, "b") == [1, 2, 3]
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    assert record["doubled"] == ["a"] and record["missing"] == ["b"] and record["reread"] is True

    # the cascade: every plain sync, failing or not, is refused and changes nothing
    for bad in (True, False):
        result = _sync(project, method, 5, bad=bad)
        assert result["status"] == "failed"
        assert result["error_type"] == ABORTED_LOAD_ERROR_TYPE
        assert "dango sync ev --full-refresh" in result["error"]
        assert str(_marker(project)) in result["error"]
    assert _ids(project, "a") == [1, 2, 3, 4, 5]

    assert _sync(project, method, 6, full_refresh=True)["status"] == "success"
    assert not _marker(project).exists()
    assert _ids(project, "a") == list(range(1, 7))
    assert _ids(project, "b") == list(range(1, 7))
    assert _sync(project, method, 7)["status"] == "success"
    assert _ids(project, "a") == list(range(1, 8))
    assert _ids(project, "b") == list(range(1, 8))


@pytest.mark.parametrize("method", METHODS)
def test_deleting_the_stop_reads_the_load_again(tmp_path: Path, method: str) -> None:
    """The way on without a full refresh costs what the message says: a twice, nothing missing."""
    project = _prepared(tmp_path, method)
    _failing_sync(project, method, 5)
    _marker(project).unlink()
    assert _sync(project, method, 6)["status"] == "success"
    assert _ids(project, "a") == [1, 2, 3, 4, 4, 5, 5, 6]
    assert _ids(project, "b") == list(range(1, 7))


@pytest.mark.parametrize("method", METHODS)
def test_exact_restore_writes_no_stop(tmp_path: Path, method: str) -> None:
    """Only a merge table with a key was committed: the old position reads it again exactly."""
    project = _prepared(tmp_path, method, a_merge=True)
    _failing_sync(project, method, 5, a_merge=True)
    assert not _marker(project).exists()
    assert _sync(project, method, 6, a_merge=True)["status"] == "success"
    assert _ids(project, "a") == list(range(1, 7))
    assert _ids(project, "b") == list(range(1, 7))


@pytest.mark.parametrize("method", METHODS)
def test_unknown_run_ids_do_not_keep_a_state_past_the_aborted_rows(
    tmp_path: Path, method: str
) -> None:
    """dlt cannot say this run's packages and listing them fails: the state was kept, and b's
    rows that did not load were then skipped for good. Now the old state goes back, with the stop."""
    project = _prepared(tmp_path, method)
    with (
        patch.object(RunLoadIds, "ids", new_callable=PropertyMock, return_value=None),
        patch("dango.ingestion.dlt_runner._listed", return_value=None),
    ):
        _failing_sync(project, method, 5)
    assert _marker(project).exists()
    _marker(project).unlink()
    assert _sync(project, method, 6)["status"] == "success"
    assert _ids(project, "b") == list(range(1, 7))  # 4 and 5 were not skipped


def test_retry_without_the_failing_resource_does_not_skip_aborted_rows(tmp_path: Path) -> None:
    """The registry method's retry without a failing resource kept the new position, past b's
    aborted rows. It is not tried after an aborted load."""
    project = _prepared(tmp_path, "dlt")
    with patch.object(DltPipelineRunner, "_identify_failing_resource", return_value="b"):
        _failing_sync(project, "dlt", 5)
    assert _marker(project).exists()
    assert _sync(project, "dlt", 6, full_refresh=True)["status"] == "success"
    assert _sync(project, "dlt", 7)["status"] == "success"
    assert _ids(project, "a") == list(range(1, 8))
    assert _ids(project, "b") == list(range(1, 8))


@pytest.mark.parametrize("method", METHODS)
def test_an_older_waiting_package_aborted_by_this_load(tmp_path: Path, method: str) -> None:
    """A package an earlier failed load left (its position kept) is aborted by this sync's load:
    putting back this sync's backup does not read its rows again. Refused, full refresh repairs."""
    project = fc.new_project(tmp_path / "project")
    assert _sync(project, method, 3)["status"] == "success"
    real_load = Pipeline.load
    with patch.object(Pipeline, "load", side_effect=RuntimeError("disk gone")):
        with pytest.raises(RuntimeError, match="disk gone"):
            _sync(project, method, 5, bad=True)  # its package waits with b's bad row
    _check_b(project)
    with patch.object(Pipeline, "load", real_load):
        _failing_sync(project, method, 6)  # loads the waiting package first: it is aborted
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    assert record["reread"] is False and record["missing"] == ["b"]
    assert _sync(project, method, 6)["status"] == "failed"
    assert _sync(project, method, 6, full_refresh=True)["status"] == "success"
    assert _sync(project, method, 7)["status"] == "success"
    assert _ids(project, "a") == list(range(1, 8))
    assert _ids(project, "b") == list(range(1, 8))


@pytest.mark.parametrize("method", METHODS)
def test_an_interrupt_after_the_abort_leaves_the_stop(tmp_path: Path, method: str) -> None:
    """Ctrl+C (or a kill) after dlt aborted the package, while the lock is released: the stop is
    already written, with the worst case (the new position kept)."""
    project = _prepared(tmp_path, method)
    with (
        patch(
            "dango.platform.common.metabase_lifecycle.stop_metabase_for_writes", return_value=True
        ),
        patch(
            "dango.platform.common.metabase_lifecycle.start_metabase_after_writes",
            side_effect=KeyboardInterrupt,
        ),
    ):
        result = _sync(project, method, 5, bad=True)
    assert result["status"] == "interrupted"
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    assert record["reread"] is False and record["doubled"] == ["a"]
    assert _sync(project, method, 6)["error_type"] == ABORTED_LOAD_ERROR_TYPE


@pytest.mark.parametrize("method", METHODS)
def test_the_stop_stays_when_the_refreshed_position_is_not_saved(
    tmp_path: Path, method: str
) -> None:
    project = _prepared(tmp_path, method)
    _failing_sync(project, method, 5)
    with patch("dango.ingestion.dlt_runner.adopt_staged_state", side_effect=OSError("locked")):
        assert _sync(project, method, 6, full_refresh=True)["status"] == "success"
    assert _marker(project).exists()
    assert _sync(project, method, 6, full_refresh=True)["status"] == "success"
    assert not _marker(project).exists()


@pytest.mark.parametrize("method", METHODS)
def test_a_stop_that_cannot_be_saved_is_said(
    tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _prepared(tmp_path, method)
    with patch.object(aborted_load, "write_text_atomic", side_effect=OSError("disk full")):
        _failing_sync(project, method, 5)
    assert not _marker(project).exists()
    out = " ".join(capsys.readouterr().out.split())
    assert "could not be saved" in out and "dango sync ev --full-refresh" in out
    assert "are stopped until" not in out  # nothing stops them: the record was not saved


@pytest.mark.parametrize("method", METHODS)
def test_a_failed_rewrite_keeps_the_stop_on_disk(
    tmp_path: Path, method: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The write as the load raised works, the rewrite after the put-back fails: the worst-case
    stop stays and the next plain sync is refused."""
    project = _prepared(tmp_path, method)
    real = aborted_load.write_marker
    calls: list[int] = []

    def second_fails(folder: Path, record: AbortedLoad) -> None:
        calls.append(1)
        if len(calls) > 1:
            raise OSError("disk full")
        real(folder, record)

    with patch.object(aborted_load, "write_marker", side_effect=second_fails):
        _failing_sync(project, method, 5)
    assert len(calls) == 2
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    assert record["reread"] is False and record["doubled"] == ["a"]
    assert "are stopped until" in " ".join(capsys.readouterr().out.split())
    assert _sync(project, method, 6)["error_type"] == ABORTED_LOAD_ERROR_TYPE


@pytest.mark.parametrize("method", METHODS)
def test_no_state_backup_records_the_rows_as_missing(tmp_path: Path, method: str) -> None:
    """Without a state backup nothing is put back, so the new state stays, past b's rows: recorded
    even when the committed table rewrites its keys (a merge with a key)."""
    project = _prepared(tmp_path, method, a_merge=True)
    with patch.object(DltPipelineRunner, "_backup_dlt_state", return_value=None):
        _failing_sync(project, method, 5, a_merge=True)
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    # a's merge step may not have run either (dlt runs it after the package's jobs)
    assert record["reread"] is False and "b" in record["missing"] and record["doubled"] == []


@pytest.mark.parametrize("method", METHODS)
def test_an_error_after_the_abort_still_says_what_was_done(tmp_path: Path, method: str) -> None:
    """Another error after dlt's (Metabase does not start again): dlt's is found in its context,
    and the stop says the old position was put back."""
    project = _prepared(tmp_path, method)
    with (
        patch(
            "dango.platform.common.metabase_lifecycle.stop_metabase_for_writes", return_value=True
        ),
        patch(
            "dango.platform.common.metabase_lifecycle.start_metabase_after_writes",
            side_effect=RuntimeError("docker gone"),
        ),
        pytest.raises(RuntimeError, match="docker gone"),
    ):
        _sync(project, method, 5, bad=True)
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    assert record["reread"] is True and record["doubled"] == ["a"]


class _Killed(BaseException):
    """Stands in for a hard kill: no handler of the runner catches it, so nothing after it runs."""


@pytest.mark.parametrize("first_write", ["saved", "lost"])
@pytest.mark.parametrize("method", METHODS)
def test_a_kill_before_the_position_is_put_back_leaves_the_stop(
    tmp_path: Path, method: str, first_write: str
) -> None:
    """The exact case (only a merge table with a key was committed): the stop may go only once the
    old position is back. Killed before the put-back, the new position stays, past b's rows. When
    the write as the load raised was lost, the failure handling writes it before the put-back."""
    project = _prepared(tmp_path, method, a_merge=True)
    with (
        patch.object(DltPipelineRunner, "_restore_dlt_state", side_effect=_Killed),
        (
            patch("dango.ingestion.dlt_runner._note_aborted_load")
            if first_write == "lost"
            else nullcontext()
        ),
        pytest.raises(_Killed),
    ):
        _sync(project, method, 5, bad=True, a_merge=True)
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    assert record["reread"] is False and "b" in record["missing"]
    assert _sync(project, method, 6, a_merge=True)["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert _sync(project, method, 6, a_merge=True, full_refresh=True)["status"] == "success"
    assert _ids(project, "a") == list(range(1, 7))
    assert _ids(project, "b") == list(range(1, 7))


@pytest.mark.parametrize("a_merge", [True, False], ids=["exact", "doubled"])
@pytest.mark.parametrize("method", METHODS)
def test_a_put_back_that_fails_keeps_a_true_stop(
    tmp_path: Path, method: str, a_merge: bool
) -> None:
    """The put-back fails (a held state.json on Windows): the new position stays, so the stop stays
    and says so (rows missing), in the exact case too."""
    import shutil

    project = _prepared(tmp_path, method, a_merge=a_merge)
    real = DltPipelineRunner._after_failed_run

    def held_state(self: DltPipelineRunner, *args: Any, **kwargs: Any) -> None:
        with patch.object(shutil, "copy2", side_effect=PermissionError("state.json is in use")):
            real(self, *args, **kwargs)

    with patch.object(DltPipelineRunner, "_after_failed_run", held_state):
        _failing_sync(project, method, 5, a_merge=a_merge)
    record = json.loads(_marker(project).read_text(encoding="utf-8"))
    assert record["reread"] is False and "b" in record["missing"]
    result = _sync(project, method, 6, a_merge=a_merge)
    assert result["error_type"] == ABORTED_LOAD_ERROR_TYPE
    assert "may then stay missing" in " ".join(result["error"].split())
    assert _sync(project, method, 6, a_merge=a_merge, full_refresh=True)["status"] == "success"
    assert _ids(project, "a") == list(range(1, 7))
    assert _ids(project, "b") == list(range(1, 7))


# --- what is recorded -------------------------------------------------------------------------


class _Job:
    def __init__(self, table: str) -> None:
        self.job_file_info = type("F", (), {"table_name": table})()


class _Package:
    def __init__(self, load_id: str, tables: dict[str, Any], done: list[str], failed: list[str]):
        self.load_id = load_id
        self.state = "aborted"
        self.schema = type("S", (), {"tables": tables})()
        self.jobs = {
            "completed_jobs": [_Job(t) for t in done],
            "failed_jobs": [_Job(t) for t in failed],
        }


def _table(disposition: str, key: str | None = None, **hints: Any) -> dict[str, Any]:
    columns = {"id": {"name": "id", "data_type": "bigint"}}
    if key:
        columns["id"][key] = True
    return {"write_disposition": disposition, "columns": columns, **hints}


@pytest.mark.parametrize(
    ("table", "doubles"),
    [
        (_table("append"), True),
        (_table("merge"), True),  # merge without a key appends
        (_table("merge", "primary_key"), False),
        (_table("merge", "merge_key"), False),
        (_table("merge", **{"x-merge-strategy": "scd2"}), False),
        (_table("replace"), False),
    ],
)
def test_which_committed_tables_a_reread_doubles(table: dict[str, Any], doubles: bool) -> None:
    tables = {"t": {"name": "t", **table}, "f": {"name": "f", **_table("append")}}
    package = _Package("1.1", tables, ["t", "_dlt_pipeline_state"], ["f"])
    record = aborted_load.assess([package], frozenset({"1.1"}), state_put_back=True)
    if doubles:
        assert record == AbortedLoad(("1.1",), ("t",), ("f",), True)
    else:
        assert record is None


def test_a_nested_table_counts_as_its_root() -> None:
    tables = {
        "t": {"name": "t", **_table("merge", "primary_key")},
        "t__c": {"name": "t__c", "parent": "t", "columns": {}},
        "f": {"name": "f", **_table("append")},
    }
    package = _Package("1.1", tables, ["t__c"], ["f"])
    assert aborted_load.assess([package], frozenset({"1.1"}), state_put_back=True) is None


def test_a_package_that_is_not_this_runs_or_a_kept_state_is_recorded() -> None:
    tables = {"f": {"name": "f", **_table("append")}}
    package = _Package("1.1", tables, [], ["f"])
    assert aborted_load.assess([package], frozenset({"2.2"}), state_put_back=True) is not None
    assert aborted_load.assess([package], None, state_put_back=True) is not None
    assert aborted_load.assess([package], frozenset({"1.1"}), state_put_back=False) is not None
    assert aborted_load.assess([package], frozenset({"1.1"}), state_put_back=True) is None


def test_an_unreadable_record_still_refuses(tmp_path: Path) -> None:
    (tmp_path / MARKER).write_text("{not json", encoding="utf-8")
    text = aborted_load.refusal_text("ev", tmp_path)
    assert text is not None and "cannot be read" in text and "--full-refresh" in text
    assert aborted_load.refusal_text("ev", tmp_path / "none") is None


def test_the_way_on_without_a_refresh_names_the_tables_it_doubles(tmp_path: Path) -> None:
    """Deleting the marker after a put-back: the text names the tables that then hold rows twice."""
    record = AbortedLoad(load_ids=("1.5",), doubled=("a", "c"), missing=("b",), reread=True)
    aborted_load.write_marker(tmp_path, record)
    text = " ".join((aborted_load.refusal_text("ev", tmp_path) or "").split())
    assert "; tables a, c then hold the rows of load 1.5 twice (no row is missing)." in text
    aborted_load.write_marker(tmp_path, replace(record, doubled=("a",)))
    text = " ".join((aborted_load.refusal_text("ev", tmp_path) or "").split())
    assert "; table a then holds the rows of load 1.5 twice" in text
    aborted_load.write_marker(tmp_path, replace(record, reread=False))
    text = " ".join((aborted_load.refusal_text("ev", tmp_path) or "").split())
    assert "the rows that did not load may then stay missing" in text
