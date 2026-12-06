"""tests/unit/test_config_writers_locked.py

Every command that reads sources.yml or schedules.yml, changes it and saves it does that under the
config lock, so a change another command saved in between is not undone. The MCP tests start one
real `dango mcp run` server and send it tool calls together, the way an agent that calls tools in
parallel does.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from click.testing import CliRunner

from dango.config.helpers import save_config
from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.schedules import load_schedules_config
from dango.ingestion.sources.setup_service import append_source

pytestmark = pytest.mark.unit

_TIMEOUT_SECONDS = 60


def _local(name: str) -> DataSource:
    return DataSource(
        name=name,
        type="local_files",
        local_files={"directory": f"data/uploads/{name}", "file_pattern": "*.csv"},
    )


@pytest.fixture
def project(tmp_path: Path, sample_config) -> Path:
    sample_config.sources.sources = [_local("sa"), _local("sb")]
    save_config(sample_config, tmp_path)
    return tmp_path


def _source_names(root: Path) -> set[str]:
    return {s.name for s in ConfigLoader(root).load_sources_config().sources}


def _schedule_names(root: Path) -> set[str]:
    return {s.name for s in load_schedules_config(root).schedules}


class _McpServer:
    """One `dango mcp run` stdio server; calls sent together are answered together."""

    def __init__(self, root: Path) -> None:
        env = dict(os.environ, DANGO_PROJECT_ROOT=str(root))
        self._log = open(root / "mcp_stderr.log", "w", encoding="utf-8")  # noqa: SIM115
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "dango.cli.main", "mcp", "run"],
            cwd=root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._log,
            text=True,
            encoding="utf-8",
        )
        self._next_id = 0
        self._read(
            {
                self._send(
                    "initialize",
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    },
                )
            }
        )
        self._send("notifications/initialized", notify=True)

    def _send(self, method: str, params: dict[str, Any] | None = None, notify: bool = False):
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notify:
            self._next_id += 1
            message["id"] = self._next_id
        assert self._proc.stdin is not None
        self._proc.stdin.write(json.dumps(message) + "\n")
        self._proc.stdin.flush()
        return message.get("id")

    def _read(self, ids: set[int]) -> dict[int, dict[str, Any]]:
        got: dict[int, dict[str, Any]] = {}
        assert self._proc.stdout is not None
        while ids - got.keys():
            line = self._proc.stdout.readline()
            assert line, "the MCP server closed (see mcp_stderr.log in the project)"
            reply = json.loads(line)
            if reply.get("id") in ids:
                got[reply["id"]] = reply
        return got

    def call_together(self, calls: list[tuple[str, dict[str, Any]]]) -> list[str]:
        """Send all calls without waiting; return the text of the answers that are errors."""
        ids = [self._send("tools/call", {"name": n, "arguments": a}) for n, a in calls]
        answers = self._read({i for i in ids if i is not None})
        return [
            json.dumps(a)[:300]
            for a in answers.values()
            if "error" in a or a.get("result", {}).get("isError")
        ]

    def close(self) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.close()
        try:
            self._proc.wait(timeout=_TIMEOUT_SECONDS)
        finally:
            self._proc.kill()
            self._log.close()


@contextmanager
def _mcp_server(root: Path) -> Iterator[_McpServer]:
    server = _McpServer(root)
    try:
        yield server
    finally:
        server.close()


def _create(name: str) -> tuple[str, dict[str, Any]]:
    return (
        "create_source",
        {
            "source_type": "local_files",
            "source_name": name,
            "config": {"directory": f"data/uploads/{name}"},
        },
    )


class TestParallelMcpToolCalls:
    def test_create_source_with_remove_source_keeps_every_new_source(self, project: Path) -> None:
        pairs = 8
        for i in range(pairs):
            (project / "data" / "uploads" / f"r{i}").mkdir(parents=True)
            append_source(
                project,
                {
                    "name": f"r{i}",
                    "type": "local_files",
                    "local_files": {"directory": f"data/uploads/r{i}"},
                },
            )
        errors: list[str] = []
        with _mcp_server(project) as server:
            for i in range(pairs):
                errors += server.call_together(
                    [_create(f"a{i}"), ("remove_source", {"source_name": f"r{i}", "force": True})]
                )

        names = _source_names(project)
        assert errors == []
        assert [f"a{i}" for i in range(pairs) if f"a{i}" not in names] == []
        assert [f"r{i}" for i in range(pairs) if f"r{i}" in names] == []

    def test_create_source_with_update_source_keeps_every_new_source(self, project: Path) -> None:
        pairs = 8
        errors: list[str] = []
        with _mcp_server(project) as server:
            for i in range(pairs):
                errors += server.call_together(
                    [
                        _create(f"a{i}"),
                        ("update_source", {"source_name": "sa", "description": f"d{i}"}),
                    ]
                )

        names = _source_names(project)
        assert errors == []
        assert [f"a{i}" for i in range(pairs) if f"a{i}" not in names] == []

    def test_two_add_schedule_calls_keep_both_schedules(self, project: Path) -> None:
        pairs = 8
        errors: list[str] = []
        with _mcp_server(project) as server:
            for i in range(pairs):
                errors += server.call_together(
                    [
                        (
                            "add_schedule",
                            {"schedule_name": f"{p}{i}", "cron": "0 3 * * *", "sources": ["sa"]},
                        )
                        for p in ("x", "y")
                    ]
                )

        names = _schedule_names(project)
        assert errors == []
        assert [f"{p}{i}" for i in range(pairs) for p in ("x", "y") if f"{p}{i}" not in names] == []


def _schedules_file(root: Path) -> Path:
    return root / ".dango" / "schedules.yml"


def _write_schedules(root: Path, data: dict[str, Any]) -> None:
    _schedules_file(root).write_text(yaml.safe_dump(data), encoding="utf-8")


def _read_schedules(root: Path) -> dict[str, Any]:
    return yaml.safe_load(_schedules_file(root).read_text(encoding="utf-8")) or {}


_OTHER = {"name": "other", "type": "sync", "cron": "0 1 * * *", "sources": ["sa"], "enabled": True}


def _other_writer_adds_a_schedule(root: Path) -> None:
    """What another command does while this one waits for an answer: saves a new schedule."""
    data = _read_schedules(root)
    data.setdefault("schedules", []).append(dict(_OTHER))
    _write_schedules(root, data)


def _answers_then_hook(answers: list[dict[str, Any]], hook: Callable[[], None]):
    """An `inquirer.prompt` stand-in: runs *hook* before it gives the last answer."""
    remaining = list(answers)

    def prompt(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        if len(remaining) == 1:
            hook()
        return remaining.pop(0)

    return prompt


def _invoke(root: Path, args: list[str]) -> Any:
    with patch("dango.cli.utils.find_project_root", return_value=root):
        from dango.cli.main import cli

        return CliRunner().invoke(cli, args)


class TestScheduleCommandsKeepOtherChanges:
    @pytest.fixture
    def with_schedule(self, project: Path) -> Path:
        _write_schedules(
            project,
            {
                "schedules": [
                    {"name": "mine", "type": "sync", "cron": "0 6 * * *", "sources": ["sa"]}
                ]
            },
        )
        return project

    def test_schedule_add_reads_again_before_saving(self, with_schedule: Path) -> None:
        prompt = _answers_then_hook(
            [
                {"name": "daily"},
                {"type": "Sync & Transform (recommended)"},
                {"sources": ["sa"]},
                {"frequency": "Daily"},
                {"hour": "6"},
                {"minute": "0"},
                {"timezone": "UTC"},
            ],
            lambda: _other_writer_adds_a_schedule(with_schedule),
        )
        with patch("inquirer.prompt", prompt):
            result = _invoke(with_schedule, ["schedule", "add"])

        names = {s["name"] for s in _read_schedules(with_schedule)["schedules"]}
        assert names == {"mine", "other", "daily"}, result.output

    def test_schedule_remove_reads_again_before_saving(self, with_schedule: Path) -> None:
        def confirm(*_args: Any, **_kwargs: Any) -> bool:
            _other_writer_adds_a_schedule(with_schedule)
            return True

        with patch("dango.cli.commands.schedule.safe_confirm", confirm):
            result = _invoke(with_schedule, ["schedule", "remove", "mine"])

        names = {s["name"] for s in _read_schedules(with_schedule)["schedules"]}
        assert names == {"other"}, result.output

    def test_schedule_enable_holds_the_lock_from_read_to_save(self, with_schedule: Path) -> None:
        import threading

        from dango.cli.commands import schedule as schedule_module

        real_load = schedule_module._load_schedules_yaml
        other_done = threading.Event()
        started = threading.Event()

        def other() -> None:
            started.set()
            with ConfigLoader(with_schedule).config_lock():
                _other_writer_adds_a_schedule(with_schedule)
            other_done.set()

        def load_then_let_another_writer_try(root: Path) -> dict[str, Any]:
            data = real_load(root)
            if not started.is_set():
                threading.Thread(target=other).start()
                started.wait(timeout=5)
                other_done.wait(timeout=1.0)  # a lock held by this command keeps it waiting
            return data

        data = _read_schedules(with_schedule)
        data["schedules"][0]["enabled"] = False
        _write_schedules(with_schedule, data)
        with patch.object(
            schedule_module, "_load_schedules_yaml", load_then_let_another_writer_try
        ):
            result = _invoke(with_schedule, ["schedule", "enable", "mine"])
        other_done.wait(timeout=10)

        schedules = {s["name"]: s for s in _read_schedules(with_schedule)["schedules"]}
        assert set(schedules) == {"mine", "other"}, result.output
        assert schedules["mine"]["enabled"] is True

    def test_webhook_add_reads_again_before_saving(self, with_schedule: Path) -> None:
        prompt = _answers_then_hook(
            [
                {"name": "ops", "url": "https://example.com/hook", "format": "generic"},
                {"events": ["failure"]},
            ],
            lambda: _other_writer_adds_a_schedule(with_schedule),
        )
        with patch("inquirer.prompt", prompt):
            result = _invoke(with_schedule, ["schedule", "webhook", "add"])

        data = _read_schedules(with_schedule)
        assert {s["name"] for s in data["schedules"]} == {"mine", "other"}, result.output
        assert [w["name"] for w in data["notifications"]["webhooks"]] == ["ops"]

    def test_webhook_remove_reads_again_before_saving(self, with_schedule: Path) -> None:
        data = _read_schedules(with_schedule)
        data["notifications"] = {
            "webhooks": [{"name": "ops", "url": "https://example.com/hook", "format": "generic"}]
        }
        _write_schedules(with_schedule, data)

        def confirm(*_args: Any, **_kwargs: Any) -> bool:
            _other_writer_adds_a_schedule(with_schedule)
            return True

        with patch("dango.cli.commands.schedule_webhook.safe_confirm", confirm):
            result = _invoke(with_schedule, ["schedule", "webhook", "remove", "ops"])

        data = _read_schedules(with_schedule)
        assert {s["name"] for s in data["schedules"]} == {"mine", "other"}, result.output
        assert data["notifications"]["webhooks"] == []


class TestSourceLifecycleUnderTheLock:
    def test_remove_source_saves_only_a_fresh_read(self, project: Path) -> None:
        from dango.ingestion.sources import setup_lifecycle

        def other_command_adds_a_source(*_args: Any, **_kwargs: Any) -> list[str]:
            append_source(
                project,
                {"name": "late", "type": "local_files", "local_files": {"directory": "d"}},
            )
            return []

        with patch.object(setup_lifecycle, "_env_vars_matching", other_command_adds_a_source):
            setup_lifecycle.remove_source(project, "sa", force=True)

        assert _source_names(project) == {"sb", "late"}
