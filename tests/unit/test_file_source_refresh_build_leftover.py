"""tests/unit/test_file_source_refresh_build_leftover.py

A full refresh killed while it builds the new table leaves the live data as it was, and the next
full refresh of the source removes what the killed one built (real DuckDB, child process).
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from tests.factories import failure_file_scenarios as scenarios
from tests.factories.failure_cases import _run_in_child, in_project, references, reset

pytestmark = pytest.mark.unit


def _tables(project: Path) -> list[str]:
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        rows = con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = ? ORDER BY 1",
            [scenarios.SCHEMA],
        ).fetchall()
    finally:
        con.close()
    return [name for (name,) in rows]


def _record_sources(project: Path) -> set[str]:
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        rows = con.execute("SELECT DISTINCT source_name FROM _dango_file_metadata").fetchall()
    finally:
        con.close()
    return {name for (name,) in rows}


@pytest.mark.parametrize("kind", ["csv", "local_files"])
def test_the_next_full_refresh_removes_what_a_killed_one_built(kind: str, tmp_path: Path) -> None:
    name = f"{kind}-full-refresh"
    refs = references(scenarios.SCENARIOS[name], tmp_path / name)
    # killed once the first new file is in: the run has written rows somewhere by then
    point = next(p for p in refs.points if p.site.endswith("_load_new_file") and p.occurrence == 2)
    project = reset(refs)
    with in_project(project):
        fired, status = _run_in_child(f"{scenarios.__name__}:{name}", project, point)
        assert fired, status
        assert scenarios.read(project) == refs.before

        result = scenarios.sync(project, kind, full_refresh=True)

        assert result["status"] == "success", result.get("error")
        assert scenarios.read(project) == refs.target
        assert _tables(project) == [scenarios.NAME]
        assert _record_sources(project) == {scenarios.NAME}
