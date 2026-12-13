"""tests/factories/undo_scenarios.py

A dlt sync refused by the empty-replace guard after it extracted, so it undoes itself (old state
back, its package deleted), through both sync methods with real dlt and DuckDB. The warehouse holds
``dims`` (replace) [1, 2, 3] and ``facts`` (append, incremental on id) [1, 2]; the refused run brings
an empty ``dims`` and facts 1-5; the good sync brings dims 1-3 and facts 1-5.

``SCENARIOS`` holds the refused run with a hard kill at one step of the undo, for
``failure_kill_child`` (the kill is armed by the scenario name, in the child process only).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import dlt
import duckdb

from dango.ingestion import dlt_runner, undo_run
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import sync as sync_method
from tests.factories.failure_cases import Scenario
from tests.factories.failure_injection import hard_kill

NAME = "ud"
SCHEMA = f"raw_{NAME}"
METHODS = ("dlt", "native")
WHERE = ("restore", "between", "drop", "marker")

BEFORE = {"dims": [1, 2, 3], "facts": [1, 2]}
REFUSED = {"dims": [], "facts": [1, 2, 3, 4, 5]}
GOOD = {"dims": [1, 2, 3], "facts": [1, 2, 3, 4, 5]}


def _source(data: dict[str, list[int]]) -> Any:
    @dlt.resource(name="dims", write_disposition="replace")
    def dims() -> Any:
        yield from ({"id": i} for i in data["dims"])

    @dlt.resource(name="facts", write_disposition="append")
    def facts(cursor: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from ({"id": i} for i in data["facts"])

    @dlt.source(name=NAME)
    def src() -> Any:
        yield from (dims, facts)

    return src()


def sync(project: Path, method: str, data: dict[str, list[int]], **kw: Any) -> dict[str, Any]:
    return sync_method(DltPipelineRunner(project), method, NAME, _source(data), **kw)


def rows(project: Path) -> dict[str, list[int]]:
    """Live ids by table (sorted, duplicates kept)."""
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        return {
            t: sorted(r[0] for r in con.execute(f'SELECT id FROM "{SCHEMA}"."{t}"').fetchall())
            for t in ("dims", "facts")
        }
    finally:
        con.close()


def pipelines_dir(project: Path) -> Path:
    return dlt_runner._checked_pipeline_dir(NAME, project).parent


def backups(project: Path) -> list[Path]:
    return sorted(pipelines_dir(project).glob(f"{NAME}_backup_*"))


def _arm_kill(where: str) -> Any:
    """Patch the undo so the process is killed at one of its steps; returns an ExitStack-like."""
    import contextlib
    from unittest.mock import patch

    stack = contextlib.ExitStack()
    if where == "restore":
        real_copy, calls = undo_run._copy_over, []

        def copy_then_kill(src: Path, dst: Path) -> None:
            if calls:
                hard_kill()  # one file is put back, the next is not
            calls.append(1)
            real_copy(src, dst)

        stack.enter_context(patch.object(undo_run, "_copy_over", copy_then_kill))
    elif where == "between":
        real_put = undo_run.put_back_state

        def put_then_kill(*args: Any) -> None:
            real_put(*args)
            hard_kill()

        stack.enter_context(patch.object(undo_run, "put_back_state", put_then_kill))
    elif where == "drop":
        real_storages = dlt_runner._waiting_storages

        def half_delete(pipeline: Any) -> Any:
            first, second = real_storages(pipeline)

            def delete_part_then_kill(load_id: str, **kw: Any) -> None:
                package = Path(first.storage.make_full_path(first.get_package_path(load_id)))
                victim = next(p for p in sorted(package.rglob("*")) if p.is_file())
                victim.unlink()  # a package with a job file gone, as a kill inside rmtree leaves it
                hard_kill()

            first.delete_package = delete_part_then_kill
            return first, second

        stack.enter_context(patch.object(dlt_runner, "_waiting_storages", half_delete))
    else:

        def kill(_backup: Path) -> None:
            hard_kill()

        stack.enter_context(patch.object(undo_run, "remove_marker", kill))
    return stack


def kill_scenario(method: str, where: str) -> Scenario:
    def prepare(project: Path) -> None:
        assert sync(project, method, BEFORE)["status"] == "success"

    def run(project: Path) -> Any:
        with _arm_kill(where):
            return sync(project, method, REFUSED)

    return Scenario(
        name=f"{method}-{where}",
        prepare=prepare,
        run=run,
        read=lambda project: {},
        follow=None,
    )


SCENARIOS: dict[str, Scenario] = {
    f"{method}-{where}": kill_scenario(method, where) for method in METHODS for where in WHERE
}
