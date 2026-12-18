"""tests/unit/test_config_concurrent_writes.py

Two writers of the configuration files at the same moment never corrupt a file, and one writer's
change is not undone by another writer's older copy (`dango source add`, source enable/disable).
"""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from dango.config.helpers import load_config, save_config
from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.ingestion.sources import setup_lifecycle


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


def _enabled(root: Path) -> dict[str, bool]:
    return {s.name: s.enabled for s in load_config(root).sources.sources}


@pytest.mark.unit
class TestSaveYamlTwoWriters:
    def test_two_threads_saving_one_file_never_fail_or_corrupt_it(self, tmp_path: Path) -> None:
        target = tmp_path / ".dango" / "sources.yml"
        target.parent.mkdir()
        loader = ConfigLoader(tmp_path)
        long_doc = {"version": "1.0", "sources": [{"name": f"source_{i}"} for i in range(60)]}
        short_doc = {"version": "1.0", "sources": []}
        barrier = threading.Barrier(2)
        errors: list[str] = []

        def writer(doc: dict) -> None:
            barrier.wait()
            for _ in range(250):
                try:
                    loader.save_yaml(doc, target)
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=writer, args=(d,)) for d in (long_doc, short_doc)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert yaml.safe_load(target.read_text(encoding="utf-8")) in (long_doc, short_doc)
        assert [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.unit
class TestLostUpdates:
    def test_enabling_one_source_does_not_undo_another_writers_change(self, project: Path) -> None:
        """Writer A reads the config, writer B changes another source, then A saves."""
        real_load = setup_lifecycle._load_with_source
        a_has_read = threading.Event()
        b_is_done = threading.Event()
        a_thread = threading.current_thread()

        def slow_load(root: Path, name: str):
            result = real_load(root, name)
            if threading.current_thread() is a_thread:
                a_has_read.set()
                b_is_done.wait(timeout=1.5)  # writer B gets this long to finish
            return result

        def writer_b() -> None:
            a_has_read.wait(timeout=5)
            setup_lifecycle.set_source_enabled(project, "sb", False)
            b_is_done.set()

        b = threading.Thread(target=writer_b)
        b.start()
        with patch.object(setup_lifecycle, "_load_with_source", slow_load):
            setup_lifecycle.set_source_enabled(project, "sa", False)
        b_is_done.set()
        b.join()

        assert _enabled(project) == {"sa": False, "sb": False}

    def test_source_add_keeps_a_change_made_while_its_question_is_open(self, project: Path) -> None:
        from dango.cli.source_wizard import SourceWizard

        def other_process_disables_sb(*_args, **_kwargs):
            setup_lifecycle.set_source_enabled(project, "sb", False)
            return {"empty_sync_choice": "Keep the existing data, fail the sync, and alert you"}

        inquirer = MagicMock()
        inquirer.prompt.side_effect = other_process_disables_sb
        with patch("dango.cli.source_wizard.inquirer", inquirer):
            SourceWizard(project)._save_source(
                {
                    "name": "newcsv",
                    "type": "csv",
                    "csv": {"directory": "data/uploads/newcsv", "file_pattern": "*.csv"},
                }
            )

        assert _enabled(project) == {"sa": True, "sb": False, "newcsv": True}

    def test_source_add_holds_the_lock_between_reading_and_saving(self, project: Path) -> None:
        """Another writer that starts after the wizard has read the file waits for its save."""
        from dango.cli.source_wizard import SourceWizard

        real_load = ConfigLoader.load_sources_config
        other_done = threading.Event()
        started = threading.Event()

        def other_writer() -> None:
            started.set()
            setup_lifecycle.set_source_enabled(project, "sb", False)
            other_done.set()

        def load_then_let_another_writer_try(self_: ConfigLoader):
            config = real_load(self_)
            if not started.is_set():
                threading.Thread(target=other_writer).start()
                started.wait(timeout=5)
                other_done.wait(timeout=1.0)  # a locked wizard keeps it waiting this long
            return config

        inquirer = MagicMock()
        inquirer.prompt.return_value = {
            "empty_sync_choice": "Keep the existing data, fail the sync, and alert you"
        }
        with (
            patch("dango.cli.source_wizard.inquirer", inquirer),
            patch.object(ConfigLoader, "load_sources_config", load_then_let_another_writer_try),
        ):
            SourceWizard(project)._save_source(
                {
                    "name": "newcsv",
                    "type": "csv",
                    "csv": {"directory": "data/uploads/newcsv", "file_pattern": "*.csv"},
                }
            )
        other_done.wait(timeout=10)

        assert _enabled(project) == {"sa": True, "sb": False, "newcsv": True}


@pytest.mark.unit
class TestConfigWriteLock:
    def test_a_second_holder_waits_and_the_same_thread_may_nest(self, tmp_path: Path) -> None:
        (tmp_path / ".dango").mkdir()  # a Dango project (no lock is taken in any other folder)
        loader = ConfigLoader(tmp_path)
        order: list[str] = []
        first_has_it = threading.Event()

        def second() -> None:
            first_has_it.wait(timeout=5)
            with loader.config_lock():
                order.append("second")

        t = threading.Thread(target=second)
        t.start()
        with loader.config_lock():
            first_has_it.set()
            with loader.config_lock():  # nested use in one thread does not deadlock
                order.append("first")
            t.join(timeout=0.3)
            assert order == ["first"]  # the other thread is still waiting
        t.join(timeout=5)
        assert order == ["first", "second"]


@pytest.mark.unit
class TestParallelCallsInOneProcess:
    """One MCP server runs tool calls in worker threads of one process."""

    def test_parallel_create_source_calls_keep_every_source(self, project: Path) -> None:
        from dango.ingestion.sources.setup_service import create_source

        barrier = threading.Barrier(2)
        errors: list[str] = []

        def create_many(prefix: str) -> None:
            barrier.wait()
            for i in range(6):
                try:
                    create_source(
                        project,
                        "local_files",
                        f"{prefix}{i}",
                        {"directory": f"data/uploads/{prefix}{i}"},
                    )
                except Exception as exc:
                    errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=create_many, args=(p,)) for p in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        names = set(_enabled(project))
        assert names == {"sa", "sb", *(f"{p}{i}" for p in ("a", "b") for i in range(6))}

    def test_parallel_enable_calls_leave_a_valid_file_with_each_last_value(
        self, project: Path
    ) -> None:
        barrier = threading.Barrier(2)

        def flip(name: str) -> None:
            barrier.wait()
            for i in range(40):
                setup_lifecycle.set_source_enabled(project, name, i % 2 == 1)

        threads = [threading.Thread(target=flip, args=(n,)) for n in ("sa", "sb")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert _enabled(project) == {"sa": True, "sb": True}
