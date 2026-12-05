"""tests/unit/test_sync_source_lock_starts.py

Web, scheduled, CLI and MCP starts of a source that is already syncing load nothing and say so.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
import yaml
from click.testing import CliRunner

import dango
from dango.cli.commands import mcp_operations
from dango.cli.commands.source import sync as sync_command
from dango.platform import sync_process
from dango.platform.scheduling import jobs
from tests.factories.dlt_state_projects import isolate_home
from tests.factories.sync_holder import run_here, syncing_elsewhere, wait_for
from tests.unit.test_schedule_history_api import _create_db

pytestmark = pytest.mark.unit

ROWS = 20

# An incremental append source that stays inside extract, until "release" appears, while the
# file "slow" exists.
SOURCE = textwrap.dedent(
    f"""
    import os
    import time
    from pathlib import Path

    import dlt

    ROOT = Path(__file__).resolve().parents[1]


    @dlt.source
    def slow_source():
        @dlt.resource(write_disposition="append")
        def ticks(cursor=dlt.sources.incremental("id", initial_value=-1)):
            for i in range({ROWS}):
                if i <= cursor.last_value:
                    continue
                if i == 5 and (ROOT / "slow").exists():
                    (ROOT / ("extracting_" + str(os.getpid()))).write_text("y", encoding="utf-8")
                    deadline = time.time() + 120
                    while not (ROOT / "release").exists() and time.time() < deadline:
                        time.sleep(0.05)
                yield {{"id": i}}

        return ticks
    """
)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    isolate_home(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("PYTHONPATH", str(Path(dango.__file__).resolve().parents[1]))
    root = tmp_path / "proj"
    (root / ".dango").mkdir(parents=True)
    (root / "data").mkdir()
    _create_db(root / ".dango")
    (root / "custom_sources").mkdir()
    (root / "custom_sources" / "slow_src.py").write_text(SOURCE, encoding="utf-8")
    project_yml = {"project": {"name": "L", "created_by": "t@example.com", "purpose": "tests"}}
    (root / ".dango" / "project.yml").write_text(yaml.safe_dump(project_yml), encoding="utf-8")
    native = {"source_module": "slow_src", "source_function": "slow_source"}
    source = {"name": "slow", "type": "dlt_native", "enabled": True, "dlt_native": native}
    (root / ".dango" / "sources.yml").write_text(
        yaml.safe_dump({"version": "1.0", "sources": [source]}), encoding="utf-8"
    )
    return root


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[Any]]]:
    started: list[subprocess.Popen[Any]] = []
    yield started
    for child in started:
        if child.poll() is None:
            child.kill()
            child.wait(10)


def _start(root: Path, children: list[subprocess.Popen[Any]]) -> tuple[subprocess.Popen[Any], str]:
    """Start a sync the way the web UI does: a `sync_trigger` subprocess."""
    process, sync_id, _log = sync_process.launch_sync_subprocess(
        root, sources=["slow"], skip_dbt=True, source_label="ui"
    )
    children.append(process)
    return process, sync_id


def _rows(root: Path) -> tuple[int, int]:
    conn = duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True)
    try:
        row = conn.execute("select count(*), count(distinct id) from raw_slow.ticks").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0]), int(row[1])


def _status(root: Path, sync_id: str) -> dict[str, Any]:
    return sync_process.read_sync_status(root, sync_id) or {}


def _until_ended_or_extracting(root: Path, process: subprocess.Popen[Any]) -> None:
    deadline = time.time() + 90
    while process.poll() is None and not (root / f"extracting_{process.pid}").exists():
        assert time.time() < deadline, "the second sync neither ended nor started loading"
        time.sleep(0.05)


def test_a_second_web_start_loads_each_row_once(
    project: Path, children: list[subprocess.Popen[Any]]
) -> None:
    (project / "slow").write_text("y", encoding="utf-8")
    first, first_id = _start(project, children)
    wait_for(project / f"extracting_{first.pid}", first)
    second, second_id = _start(project, children)
    _until_ended_or_extracting(project, second)
    (project / "release").write_text("y", encoding="utf-8")
    assert first.wait(120) == 0 and second.wait(120) == 0

    assert _rows(project) == (ROWS, ROWS)
    assert _status(project, first_id)["phase"] == "completed"
    refused = _status(project, second_id)
    assert refused["phase"] == "failed"
    assert refused["error_type"] == "already_running"
    assert "a sync of this source is already running" in refused["error"]
    assert f"process {first.pid}," in refused["error"]


def test_a_sync_killed_while_loading_does_not_block_the_next_one(
    project: Path, children: list[subprocess.Popen[Any]]
) -> None:
    (project / "slow").write_text("y", encoding="utf-8")
    first, _ = _start(project, children)
    wait_for(project / f"extracting_{first.pid}", first)
    second, second_id = _start(project, children)
    _until_ended_or_extracting(project, second)
    assert second.wait(60) == 0
    assert _status(project, second_id).get("error_type") == "already_running"  # held until killed
    first.kill()
    first.wait(30)
    (project / "slow").unlink()

    third, third_id = _start(project, children)
    assert third.wait(120) == 0
    assert _status(project, third_id)["phase"] == "completed"
    assert _rows(project) == (ROWS, ROWS)


@pytest.mark.parametrize("others", [[], ["other"]], ids=["only_source", "beside_another"])
def test_a_scheduled_start_records_why_and_leaves_models_alone(
    project: Path, children: list[subprocess.Popen[Any]], others: list[str]
) -> None:
    sources_yml = project / ".dango" / "sources.yml"
    config = yaml.safe_load(sources_yml.read_text(encoding="utf-8"))
    config["sources"] += [{**config["sources"][0], "name": name} for name in others]
    sources_yml.write_text(yaml.safe_dump(config), encoding="utf-8")
    records: list[tuple[str, str]] = []
    real_launch = sync_process.launch_sync_subprocess

    def launch(*args: Any, **kwargs: Any) -> Any:
        launched = real_launch(*args, **kwargs)
        children.append(launched[0])
        return launched

    def record(_root: Any, _name: Any, _id: Any, action: str, **kwargs: Any) -> None:
        records.append((action, str(kwargs.get("error", ""))))

    previous = jobs._scheduler_service
    jobs._scheduler_service = None
    try:
        with (
            syncing_elsewhere(project, "slow"),
            patch("dango.platform.sync_process.launch_sync_subprocess", launch),
            patch("dango.platform.scheduling.jobs._try_finish_record", record),
            patch("dango.platform.scheduling.jobs._broadcast"),
            patch("dango.utils.dbt_status.mark_source_models_stale") as stale,
        ):
            jobs.run_scheduled_sync(
                "hourly", ["slow", *others], project_root=str(project), skip_dbt=True
            )
            # looked at while the other sync still holds the source
            opened_warehouse = (project / "data" / "warehouse.duckdb").exists()
    finally:
        jobs._scheduler_service = previous

    [(action, error)] = records
    assert action == "record_failure"
    assert "a sync of this source is already running" in error
    assert [c.args[1] for c in stale.call_args_list] == [[]]
    if others:  # the free source of the same schedule still synced
        assert "other" not in error
        conn = duckdb.connect(str(project / "data" / "warehouse.duckdb"), read_only=True)
        try:
            query = "select table_schema from information_schema.tables where table_name = 'ticks'"
            assert conn.execute(query).fetchall() == [("raw_other",)]
        finally:
            conn.close()
    else:
        assert not opened_warehouse


def test_dango_sync_exits_1_and_says_why(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(project)
    with syncing_elsewhere(project, "slow"), patch("dango.cli.scaffold.enforce_scaffold"):
        result = CliRunner().invoke(sync_command, ["slow", "--yes"], obj={})
    assert result.exit_code == 1, result.output
    output = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).split())
    assert "a sync of this source is already running" in output
    assert "Sync failed for 1 source(s)" in output


def test_the_mcp_tool_returns_failed_and_says_why(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_operations, "_get_project_root", lambda: project)
    with syncing_elsewhere(project, "slow"):
        result = mcp_operations.run_sync("slow")
    assert result["status"] == "failed", json.dumps(result, default=str)
    [failed] = result["failed_sources"]
    assert failed["error_type"] == "already_running"
    assert "a sync of this source is already running" in failed["error"]


@pytest.mark.parametrize("ending", ["killed", "finished"])
def test_a_process_forked_during_a_sync_does_not_keep_the_source(
    project: Path, children: list[subprocess.Popen[Any]], ending: str
) -> None:
    """A forked worker that outlives its sync (a stuck pool worker) must not hold the lock."""
    script = textwrap.dedent(
        """
        import os, sys, time
        from pathlib import Path
        from tests.factories.sync_holder import run_here

        root, ending = Path(sys.argv[1]), sys.argv[2]

        def load(name):
            worker = os.fork()
            if worker == 0:
                time.sleep(60)
                os._exit(0)
            (root / "worker.pid").write_text(str(worker), encoding="utf-8")
            if ending == "killed":
                os.kill(os.getpid(), 9)

        run_here(root, "slow", load=load)
        """
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(project), ending], stdout=subprocess.DEVNULL
    )
    children.append(holder)
    holder.wait(90)
    worker = int((project / "worker.pid").read_text(encoding="utf-8"))
    try:
        assert run_here(project, "slow")[1] == ["slow"]
    finally:
        os.kill(worker, 9)
