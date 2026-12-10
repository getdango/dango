"""tests/unit/test_possible_duplicates_kill.py

A resumed load that writes append rows twice must save a warning naming the table, never delete.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from tests.factories import failure_cases as fc
from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_injection import KILL_EXIT_CODE

pytestmark = pytest.mark.unit

RECORD = Path(".dango") / "state" / "possible_duplicates" / f"{scenarios.NAME}.json"
# What the log table holds after the run: ids 1-8 once (the BEFORE sync had 1-5)
LOG_ONCE = Counter((i, f"l{i}") for i in range(1, 9))


def prepared(tmp_path: Path, name: str) -> Path:
    project = fc.new_project(tmp_path / "project")
    with fc.in_project(project):
        scenarios.SCENARIOS[name].prepare(project)
    return project


def kill(
    project: Path,
    name: str,
    table: str,
    step: str,
    where: str = "marker",
    workers: int = 0,
    sql: bool = False,
) -> None:
    """Run *step* in a child that ends itself just before dlt marks *table*'s first job done.

    *workers* > 0 sets dlt's number of load workers (one runs the jobs one after another).
    A test that checks exactly which tables are warned uses one worker. With several workers,
    another table's job (in these scenarios, the merge table ``events``) can also be committed but
    not yet marked done when the run is killed. Dango then rightly warns about that table too.
    *sql* picks the table's SQL merge step instead of its load file.
    """
    env = {**os.environ, **fc.QUIET_ENV, **fc.project_env(project)}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(fc.REPO_ROOT), env.get("PYTHONPATH")]))
    env["PYTHONUTF8"] = "1"  # the child prints emoji; a Windows pipe would use the ANSI code page
    env["MARKER_KILL_WHERE"] = where
    env["MARKER_KILL_FORMAT"] = "sql" if sql else ""
    if workers:
        env["LOAD__WORKERS"] = str(workers)
    command = [
        sys.executable,
        "-m",
        "tests.factories.marker_kill_child",
        name,
        str(project),
        table,
        step,
    ]
    # Our own interpreter and module, fixed arguments
    done = subprocess.run(
        command,
        cwd=fc.REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=fc.CHILD_TIMEOUT,
        check=False,
    )
    tail = (done.stdout + done.stderr).strip().splitlines()[-3:]
    assert done.returncode == KILL_EXIT_CODE, f"child did not reach the point: {tail}"


def follow(project: Path, name: str) -> Any:
    scenario = scenarios.SCENARIOS[name]
    assert scenario.follow is not None
    with fc.in_project(project):
        return scenario.follow(project)


def record(project: Path) -> dict[str, Any] | None:
    path = project / RECORD
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def log_rows(project: Path) -> Counter:
    return scenarios.read(project)["log"]


def message_queries(project: Path) -> list[str]:
    from dango.ingestion.possible_duplicates import read_warning, warning_text

    warning = read_warning(project, scenarios.NAME)
    assert warning is not None
    text = warning_text(warning)
    return [line.strip() for line in text.splitlines() if line.strip().startswith("SELECT")]


@pytest.mark.parametrize("name", ["dlt-incremental-plain-sync", "native-incremental-plain-sync"])
def test_resumed_append_job_sets_the_warning(tmp_path: Path, name: str) -> None:
    project = prepared(tmp_path, name)
    kill(project, name, "log", "run", workers=1)
    assert record(project) is None, "the killed run itself has nothing to warn about yet"

    result = follow(project, name)

    assert result["status"] == "success"
    saved = record(project)
    assert saved is not None, "the sync that resumed the job must save the warning"
    assert saved["dataset"] == scenarios.SCHEMA
    assert list(saved["tables"]) == ["log"]
    assert len(saved["tables"]["log"]) == 1
    # The rows are doubled and Dango left them as they are: nothing deleted or changed
    assert log_rows(project) == LOG_ONCE + Counter((i, f"l{i}") for i in (6, 7, 8))
    # The ready-made query in the message is read-only and finds exactly the doubled rows
    queries = message_queries(project)
    assert len(queries) == 1 and f'"{scenarios.SCHEMA}"."log"' in queries[0]
    assert saved.get("parents", {}) == {}, "a root table has no parent tables"
    assert "_dlt_id" in queries[0]
    con = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
    try:
        found = con.execute(queries[0]).fetchall()
    finally:
        con.close()
    assert sorted(copies for _, copies in found) == [2, 2, 2]


@pytest.mark.parametrize(
    ("name", "table"),
    [("native-incremental-plain-sync", "events"), ("dlt-replace-plain-sync", "dims")],
)
def test_merge_and_replace_tables_set_no_warning(tmp_path: Path, name: str, table: str) -> None:
    # One load worker: with parallel jobs, the append table's job can be committed but not yet
    # marked done when the kill comes, and then its rows really are written twice (and warned of).
    project = prepared(tmp_path, name)
    kill(project, name, table, "run", workers=1)
    assert follow(project, name)["status"] == "success"
    assert record(project) is None


def test_clean_sync_sets_no_warning(tmp_path: Path) -> None:
    name = "native-incremental-plain-sync"
    project = prepared(tmp_path, name)
    with fc.in_project(project):
        assert scenarios.SCENARIOS[name].run(project)["status"] == "success"
    assert follow(project, name)["status"] == "success"
    assert record(project) is None


def test_job_started_but_not_committed_sets_no_warning(tmp_path: Path) -> None:
    name = "native-incremental-plain-sync"
    project = prepared(tmp_path, name)
    kill(project, name, "log", "run", where="started")
    assert follow(project, name)["status"] == "success"
    assert log_rows(project) == LOG_ONCE
    assert record(project) is None


def test_warning_survives_a_second_kill_and_is_saved_once(tmp_path: Path) -> None:
    name = "native-incremental-plain-sync"
    project = prepared(tmp_path, name)
    kill(project, name, "log", "run", workers=1)
    kill(project, name, "log", "follow", workers=1)
    first = record(project)
    assert first is not None, "the warning is saved before the resumed load starts"
    assert list(first["tables"]) == ["log"]

    assert follow(project, name)["status"] == "success"
    assert record(project) == first


def test_warning_that_cannot_be_saved_stops_the_load(tmp_path: Path) -> None:
    name = "native-incremental-plain-sync"
    project = prepared(tmp_path, name)
    kill(project, name, "log", "run", workers=1)
    real_replace = os.replace

    def full_disk(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if "possible_duplicates" in str(dst):
            raise OSError(28, "No space left on device")
        real_replace(src, dst, *args, **kwargs)

    with patch("dango.utils.private_files.os.replace", side_effect=full_disk):
        result = follow(project, name)

    assert result["status"] == "failed"
    assert "did not load anything" in result["error"]
    assert f"dango sync {scenarios.NAME} --full-refresh" in result["error"]
    assert record(project) is None
    assert log_rows(project) == LOG_ONCE, "no row may be written twice without a saved warning"

    assert follow(project, name)["status"] == "success"
    saved = record(project)
    assert saved is not None and list(saved["tables"]) == ["log"]
