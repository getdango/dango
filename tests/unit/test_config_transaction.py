"""tests/unit/test_config_transaction.py

Every change to a shared configuration file is one read-modify-write under the config lock
(`dango.config.transaction`): `.dlt/config.toml` and the other files a source setup writes,
`dango source edit`, `dango project rename`, and the MCP schedule tools. Each test makes a second
writer (another thread or process, as parallel tool calls or a second terminal would) act at the
moment the first has read and not yet saved, and checks that neither change is lost.
"""

from __future__ import annotations

import os
import re
import sys
import textwrap
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import tomlkit
import yaml
from click.testing import CliRunner

from dango.config.exceptions import ConfigError
from dango.config.helpers import save_config
from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.schedules import load_schedules_config
from dango.ingestion.sources.setup_lifecycle import remove_source, update_source
from dango.ingestion.sources.setup_schema import SourceSetupError
from dango.ingestion.sources.setup_service import append_source, create_source
from tests.unit.config_race_helpers import GIVE_THE_OTHER_WRITER, SecondWriter

pytestmark = pytest.mark.unit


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


def _add_local_source(root: Path, name: str) -> None:
    append_source(
        root, {"name": name, "type": "local_files", "local_files": {"directory": f"data/{name}"}}
    )


class TestConfigTomlSurvivesParallelSourceSetup:
    def test_parallel_creates_keep_both_config_toml_sections(self, project: Path) -> None:
        """Two source types created at once: both keep their [sources.<type>] section."""
        config_toml = project / ".dlt" / "config.toml"
        config_toml.parent.mkdir(exist_ok=True)
        base = config_toml.read_text(encoding="utf-8") if config_toml.exists() else ""
        errors: list[str] = []

        def make(source_type: str, name: str, params: dict[str, Any]) -> None:
            try:
                create_source(project, source_type, name, params)
            except (SourceSetupError, ConfigError, OSError) as exc:
                errors.append(repr(exc)[:200])

        bad: list[int] = []
        for i in range(20):
            config_toml.write_text(base, encoding="utf-8")
            threads = [
                threading.Thread(
                    target=make, args=("facebook_ads", f"fb{i}", {"account_id": "123456789"})
                ),
                threading.Thread(
                    target=make, args=("google_analytics", f"ga{i}", {"property_id": "123456"})
                ),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            keys = set(tomlkit.parse(config_toml.read_text(encoding="utf-8")).get("sources", {}))
            if keys != {"facebook_ads", "google_analytics"}:
                bad.append(i)

        assert errors == []
        assert bad == [], f"config.toml lost a section in trials {bad}"

    def test_replacing_a_source_keeps_its_type_section(self, project: Path) -> None:
        """Remove the old GA4 source while the new one is created: the section stays."""
        config_toml = project / ".dlt" / "config.toml"
        create_source(project, "google_analytics", "ga_old0", {"property_id": "1"})
        errors: list[str] = []

        def run(func: Any, *args: Any, **kwargs: Any) -> None:
            try:
                func(*args, **kwargs)
            except (SourceSetupError, ConfigError, OSError) as exc:
                errors.append(repr(exc)[:160])

        bad: list[int] = []
        for i in range(15):
            old, new = f"ga_old{i}", f"ga_old{i + 1}"
            threads = [
                threading.Thread(
                    target=run, args=(remove_source, project, old), kwargs={"force": True}
                ),
                threading.Thread(
                    target=run,
                    args=(create_source, project, "google_analytics", new, {"property_id": "1"}),
                ),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            has = "google_analytics" in tomlkit.parse(config_toml.read_text("utf-8")).get(
                "sources", {}
            )
            if new in _source_names(project) and not has:
                bad.append(i)
                from dango.ingestion.sources.setup_default_config import write_default_config

                write_default_config(project, "google_analytics")

        assert errors == []
        assert bad == [], f"the new source had no config.toml section in trials {bad}"

    def test_remove_source_decides_from_the_fresh_read(self, project: Path) -> None:
        """A same-type source another command added after the first read keeps the section."""
        from dango.ingestion.sources import setup_lifecycle

        create_source(project, "google_analytics", "ga_one", {"property_id": "1"})
        real = setup_lifecycle._load_with_source
        calls: list[int] = []

        def read_then_another_command_creates(root: Path, name: str) -> Any:
            result = real(root, name)
            calls.append(1)
            if len(calls) == 1:  # between the first read and the removal
                create_source(root, "google_analytics", "ga_two", {"property_id": "2"})
            return result

        with patch.object(setup_lifecycle, "_load_with_source", read_then_another_command_creates):
            remove_source(project, "ga_one", force=True)

        sections = tomlkit.parse((project / ".dlt" / "config.toml").read_text("utf-8"))["sources"]
        assert "ga_two" in _source_names(project)
        assert "google_analytics" in sections


class TestUpdateSourceKeepsAConcurrentCreate:
    def test_a_source_created_between_the_read_and_the_save_is_kept(self, project: Path) -> None:
        """Forced timing: another writer acts exactly between update_source's read and its save."""
        from dango.ingestion.sources import setup_lifecycle

        real = setup_lifecycle._load_with_source
        second = SecondWriter(project)

        def read_then_second_writer_runs(root: Path, name: str) -> Any:
            result = real(root, name)
            second.start_and_wait_a_moment()
            return result

        with patch.object(setup_lifecycle, "_load_with_source", read_then_second_writer_runs):
            update_source(project, "sa", description="changed")
        second.finish()

        assert _source_names(project) == {"sa", "sb", "late"}
        described = {
            s.name: s.description for s in ConfigLoader(project).load_sources_config().sources
        }
        assert described["sa"] == "changed"


def _fake_editor(tmp_path: Path, root: Path, *, other_writer_adds: str | None) -> Path:
    """An $EDITOR script: another process saves a source, then the user saves a note."""
    script = tmp_path / "fake_editor.sh"
    python_path = os.pathsep.join(p for p in sys.path if p)
    lines = ["#!/bin/sh"]
    if other_writer_adds:
        code = (
            "from pathlib import Path; "
            "from dango.ingestion.sources.setup_service import append_source; "
            f"append_source(Path({str(root)!r}), {{'name': {other_writer_adds!r}, "
            "'type': 'local_files', 'local_files': {'directory': 'data/agent'}})"
        )
        lines.append(f"PYTHONPATH={python_path!r} {sys.executable!r} -c {code!r}")
    lines.append('echo "# user note" >> "$1"')
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def _source_edit(root: Path, editor: Path) -> Any:
    from dango.cli.main import cli

    with patch("dango.config.helpers.find_project_root", return_value=root):
        return CliRunner().invoke(
            cli, ["source", "edit"], env={"EDITOR": str(editor), "VISUAL": ""}, terminal_width=200
        )


@pytest.mark.skipif(sys.platform == "win32", reason="the fake editor is a shell script")
class TestSourceEditDoesNotDropAConcurrentChange:
    def test_a_change_saved_while_the_editor_was_open_is_kept_and_the_edit_set_aside(
        self, project: Path, tmp_path: Path
    ) -> None:
        editor = _fake_editor(tmp_path, project, other_writer_adds="agent_src")

        result = _source_edit(project, editor)

        sources_yml = project / ".dango" / "sources.yml"
        assert "agent_src" in _source_names(project)
        assert "# user note" not in sources_yml.read_text(encoding="utf-8")
        side = sorted(sources_yml.parent.glob("sources.yml.edited-*"))
        assert len(side) == 1
        assert "# user note" in side[0].read_text(encoding="utf-8")
        out = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).split())
        assert result.exit_code != 0
        assert "NOT applied" in out
        assert side[0].name in out
        assert "sources.yml updated" not in out

    def test_without_a_concurrent_change_the_edit_is_saved(
        self, project: Path, tmp_path: Path
    ) -> None:
        editor = _fake_editor(tmp_path, project, other_writer_adds=None)

        result = _source_edit(project, editor)

        sources_yml = project / ".dango" / "sources.yml"
        assert result.exit_code == 0, result.output
        assert "# user note" in sources_yml.read_text(encoding="utf-8")
        assert list(sources_yml.parent.glob("sources.yml.edited-*")) == []


@pytest.mark.skipif(sys.platform == "win32", reason="the fake editor is a shell script")
class TestSourceEditHoldsTheLockWhileSaving:
    def test_a_source_added_between_the_check_and_the_save_is_kept(
        self, project: Path, tmp_path: Path
    ) -> None:
        """The check "unchanged since the editor opened" and the save are one transaction."""
        import dango.config.transaction as transaction

        editor = _fake_editor(tmp_path, project, other_writer_adds=None)
        second = SecondWriter(project, "agent_src")
        real_write = transaction.write_config_text
        saved: list[str] = []

        def second_writer_then_write(*args: Any, **kwargs: Any) -> None:
            second.start_and_wait_a_moment()  # just before the user's edit is saved
            real_write(*args, **kwargs)
            saved.append(args[1].read_text(encoding="utf-8"))

        with patch.object(transaction, "write_config_text", second_writer_then_write):
            result = _source_edit(project, editor)
        second.finish()

        sources_yml = project / ".dango" / "sources.yml"
        assert result.exit_code == 0, result.output
        assert len(saved) == 1 and "# user note" in saved[0]  # the edit was saved ...
        assert "agent_src" in _source_names(project)  # ... and the other writer's source is kept
        assert list(sources_yml.parent.glob("sources.yml.edited-*")) == []


class TestApplySourceRegistersBeforeItWritesDefaults:
    def test_a_removal_between_the_steps_keeps_the_type_section(self, project: Path) -> None:
        """Remove the old GA4 source at the moment the new one is being saved."""
        from dango.ingestion.sources import setup_service

        create_source(project, "google_analytics", "ga_old", {"property_id": "1"})
        real_append = setup_service.append_source

        def remove_old_then_append(root: Path, config: dict[str, Any]) -> None:
            remove_source(root, "ga_old", force=True)
            real_append(root, config)

        with patch.object(setup_service, "append_source", remove_old_then_append):
            create_source(project, "google_analytics", "ga_new", {"property_id": "2"})

        sections = tomlkit.parse((project / ".dlt" / "config.toml").read_text("utf-8"))["sources"]
        assert _source_names(project) == {"sa", "sb", "ga_new"}
        assert "google_analytics" in sections


class TestProjectRenameHoldsTheLock:
    def test_a_source_added_during_the_rename_read_is_kept(self, project: Path) -> None:
        from dango.cli.main import cli

        second = SecondWriter(project)
        real_load = ConfigLoader.load_config
        reads: list[int] = []

        def load_then_second_writer_runs(self: ConfigLoader) -> Any:
            config = real_load(self)
            reads.append(1)
            if len(reads) == 2:  # the read inside the rename's own transaction
                second.start_and_wait_a_moment()
            return config

        network = MagicMock()
        network.list_projects.return_value = {}
        network.get_project_info.return_value = None
        nginx = MagicMock()
        nginx.is_running.return_value = False
        hosts = MagicMock()
        hosts.add_domain.return_value = (True, "")
        with (
            patch("dango.cli.utils.find_project_root", return_value=project),
            patch("dango.platform.network.NetworkConfig", return_value=network),
            patch("dango.platform.network.NginxManager", return_value=nginx),
            patch("dango.platform.network.HostsManager", return_value=hosts),
            patch.object(ConfigLoader, "load_config", load_then_second_writer_runs),
        ):
            result = CliRunner().invoke(cli, ["rename", "renamed-project"])
        second.finish()

        assert "late" in _source_names(project), result.output
        assert ConfigLoader(project).load_config().project.name == "renamed-project"


_SCHEDULE = {"name": "mine", "type": "sync", "cron": "0 6 * * *", "sources": ["sa"]}
_OTHER = {"name": "other", "type": "sync", "cron": "0 1 * * *", "sources": ["sa"], "enabled": True}


class TestMcpScheduleToolsHoldTheLock:
    """update_schedule, set_schedule_enabled and remove_schedule read and save under the lock."""

    @pytest.fixture
    def tools(self, project: Path, monkeypatch: pytest.MonkeyPatch):
        from dango.cli.commands import mcp_schedules

        monkeypatch.setattr(mcp_schedules, "_get_project_root", lambda: project)
        monkeypatch.setattr(mcp_schedules, "_server_running", lambda root: False)
        (project / ".dango" / "schedules.yml").write_text(
            yaml.safe_dump({"schedules": [dict(_SCHEDULE, enabled=False)]}), encoding="utf-8"
        )
        return mcp_schedules

    def _with_second_writer(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> threading.Thread:
        """After the tool's read of schedules.yml, another thread saves a new schedule."""
        import dango.config.schedules as schedules_module

        real = schedules_module.load_schedules_config
        path = project / ".dango" / "schedules.yml"

        def other() -> None:
            with ConfigLoader(project).config_lock():
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                data.setdefault("schedules", []).append(dict(_OTHER))
                path.write_text(yaml.safe_dump(data), encoding="utf-8")

        thread = threading.Thread(target=other)
        started: list[int] = []

        def load_then_second_writer(root: Path) -> Any:
            loaded = real(root)
            if not started:
                started.append(1)
                thread.start()
                thread.join(timeout=GIVE_THE_OTHER_WRITER)
            return loaded

        monkeypatch.setattr(schedules_module, "load_schedules_config", load_then_second_writer)
        return thread

    def _names(self, project: Path) -> set[str]:
        return {s.name for s in load_schedules_config(project).schedules}

    def test_update_schedule(
        self, project: Path, tools: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        thread = self._with_second_writer(project, monkeypatch)
        result = tools.update_schedule("mine", cron="0 7 * * *")
        thread.join(timeout=30)
        assert "error" not in result, result
        assert self._names(project) == {"mine", "other"}

    def test_set_schedule_enabled(
        self, project: Path, tools: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        thread = self._with_second_writer(project, monkeypatch)
        result = tools.set_schedule_enabled("mine", True)
        thread.join(timeout=30)
        assert "error" not in result, result
        assert self._names(project) == {"mine", "other"}

    def test_remove_schedule(
        self, project: Path, tools: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        thread = self._with_second_writer(project, monkeypatch)
        result = tools.remove_schedule("mine")
        thread.join(timeout=30)
        assert "error" not in result, result
        assert self._names(project) == {"other"}

    @pytest.mark.parametrize("already_enabled", [True, False])
    def test_the_request_to_the_running_server_is_made_without_the_lock(
        self, project: Path, tools: Any, monkeypatch: pytest.MonkeyPatch, already_enabled: bool
    ) -> None:
        """set_schedule_enabled decides, lets go of the lock, then calls the server."""
        from dango.utils.file_lock import exclusive_file_lock

        path = project / ".dango" / "schedules.yml"
        path.write_text(
            yaml.safe_dump({"schedules": [dict(_SCHEDULE, enabled=already_enabled)]}),
            encoding="utf-8",
        )
        took_the_lock: list[bool] = []

        def activate(root: Path, schedule_name: str | None = None) -> dict[str, Any]:
            def try_lock() -> None:
                with exclusive_file_lock(root / ".dango" / "state" / "config.lock", 0.5) as held:
                    took_the_lock.append(held)

            thread = threading.Thread(target=try_lock)
            thread.start()
            thread.join(timeout=10)
            return {"activation": "reloaded"}

        monkeypatch.setattr(tools, "_activate", activate)
        tools.set_schedule_enabled("mine", True)

        assert took_the_lock == [True]


class TestWatcherReadsTheRealRefusal:
    def test_the_message_dango_prints_is_the_one_the_watcher_parses(self, tmp_path: Path) -> None:
        """Wording drift between the sync refusal and the watcher fails here."""
        from dango.ingestion.source_lock import _already_running_message
        from dango.platform.local import watcher_runner

        holder = tmp_path / "source_orders.holder.json"
        holder.write_text('{"pid": 4242, "started_at": "2026-12-01T10:00:00+00:00"}')
        message = _already_running_message("orders", holder)
        for width in (200, 60, 30):  # the console wraps long lines
            printed = " ".join(textwrap.fill(message, width=width).split())
            assert watcher_runner._refused_sources(printed) == ["orders"], width

    def test_a_real_dango_sync_refusal_is_recognised(self, project: Path) -> None:
        """Hold a source's sync lock, run the real `dango sync <source>`, read what it prints."""
        from dango.ingestion.source_lock import source_sync_lock
        from dango.platform.local import watcher_runner

        (project / "dbt").mkdir(exist_ok=True)  # the files `dango sync` checks for first
        (project / "dbt" / "dbt_project.yml").write_text("name: test\n", encoding="utf-8")
        (project / "dbt" / "profiles.yml").write_text("test: {}\n", encoding="utf-8")
        with source_sync_lock(project, "sa") as refusal:
            assert refusal is None
            ok, refused = watcher_runner._run_sync_once(project, "sa")

        assert ok is False
        assert refused == ["sa"]
