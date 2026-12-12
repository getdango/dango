"""tests/unit/test_config_docs_rollback.py

The undo of a failed `update_model` / `create_model` / `remove_model` changes only that model's
docs entry (the docs file holds the other models too, and `dbt parse` runs outside the config
lock), gives the file back byte for byte when nobody else wrote it, and leaves a model's entry
alone when another call changed it meanwhile.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from dango.transformation import model_docs, model_service, model_snapshot
from dango.transformation.model_common import ModelServiceError
from tests.unit.config_race_helpers import SecondWriter
from tests.unit.test_config_docs_writers_locked import _entries, _marts, _models_project

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# The rollback of a failed update_model / create_model / remove_model
# ---------------------------------------------------------------------------


class _Parse:
    """A stand-in for dbt parse: the baseline passes, the check after the change fails.

    While the failing parse "runs", another call is started and given a moment: it can only
    finish if the config lock is not held across the parse.
    """

    def __init__(self, other: SecondWriter) -> None:
        self.other = other
        self.calls = 0
        self.other_finished_during_parse: bool | None = None

    def __call__(self, root: Path) -> tuple[bool, str]:
        self.calls += 1
        if self.calls == 1:
            return True, ""
        self.other_finished_during_parse = self.other.start_and_wait_a_moment()
        return False, "forced"


def _update(root: Path, name: str, description: str) -> Any:
    return lambda: model_service.update_model(root, name, description=description, parse=False)


class TestRollbackKeepsParallelDocs:
    def test_a_failed_parse_keeps_a_model_another_call_saved_meanwhile(
        self, tmp_path: Path
    ) -> None:
        schema = _models_project(tmp_path)
        other = SecondWriter(action=_update(tmp_path, "mb", "B"), wait=30)
        parse = _Parse(other)

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(tmp_path, "ma", description="A", parse=True)
        other.finish()

        entries = _entries(schema)
        assert entries["mb"].get("description") == "B"
        assert "description" not in entries["ma"]
        assert parse.other_finished_during_parse is True  # dbt parse ran without the lock

    def test_a_failed_parse_keeps_the_file_another_call_created(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path, schema=False)
        other = SecondWriter(action=_update(tmp_path, "mb", "B"), wait=30)
        parse = _Parse(other)

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(tmp_path, "ma", description="A", parse=True)
        other.finish()

        assert schema.exists()
        assert _entries(schema) == {"mb": {"name": "mb", "description": "B"}}

    def test_a_failed_parse_deletes_a_file_it_created_when_nothing_else_is_in_it(
        self, tmp_path: Path
    ) -> None:
        schema = _models_project(tmp_path, schema=False)
        parse = _Parse(SecondWriter(action=lambda: None))

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(tmp_path, "ma", description="A", parse=True)

        assert not schema.exists()

    def test_a_failed_parse_puts_the_models_previous_entry_back(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path)
        before = {
            "version": 2,
            "models": [
                {
                    "name": "ma",
                    "description": "old",
                    "columns": [{"name": "x", "description": "d"}],
                },
                {"name": "mb"},
            ],
        }
        schema.write_text(yaml.safe_dump(before, sort_keys=False), encoding="utf-8")
        parse = _Parse(SecondWriter(action=lambda: None))

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(
                    tmp_path,
                    "ma",
                    description="new",
                    columns=[{"name": "x", "description": "changed"}, {"name": "y"}],
                    parse=True,
                )

        assert yaml.safe_load(schema.read_text(encoding="utf-8")) == before

    def test_the_undo_reads_and_writes_the_file_under_the_lock(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path)
        other = SecondWriter(action=_update(tmp_path, "mb", "B"))
        parse = _Parse(SecondWriter(action=lambda: None))
        undoing = threading.Event()
        real_restore = model_docs.DocsMemo.restore
        real_load = model_docs._load_yaml

        def restore(memo: model_docs.DocsMemo) -> None:
            undoing.set()
            real_restore(memo)

        def load_then_second_writer(path: Path) -> Any:
            data = real_load(path)
            if undoing.is_set():
                other.start_and_wait_a_moment()  # a call that arrives between the read and the write
            return data

        with (
            patch.object(model_service, "parse_project", parse),
            patch.object(model_docs.DocsMemo, "restore", restore),
            patch.object(model_docs, "_load_yaml", load_then_second_writer),
        ):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(tmp_path, "ma", description="A", parse=True)
        other.finish()

        entries = _entries(schema)
        assert entries["mb"].get("description") == "B"
        assert "description" not in entries["ma"]

    def test_a_failed_parse_puts_the_docs_file_back_byte_for_byte(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path)
        text = (
            "# Docs of the marts models; keep them short\n"
            "version: 2\n"
            "models:\n"
            "  - name: ma  # the main model\n"
            "    description: 'old'\n"
            "  - name: mb\n"
        )
        schema.write_bytes(text.encode("utf-8"))  # the same bytes on every platform
        sql = _marts(tmp_path) / "ma.sql"
        parse = _Parse(SecondWriter(action=lambda: None))

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(
                    tmp_path, "ma", sql="select 2 as x\n", description="new", parse=True
                )

        assert schema.read_bytes() == text.encode("utf-8")
        assert sql.read_text(encoding="utf-8") == "select 1 as x\n"

    def test_a_failed_create_puts_the_docs_file_back_byte_for_byte(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path)
        text = "# marts docs\nversion: 2\nmodels:\n- name: ma  # first\n- name: mb\n"
        schema.write_bytes(text.encode("utf-8"))  # the same bytes on every platform
        parse = _Parse(SecondWriter(action=lambda: None))

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.create_model(
                    tmp_path, "mc", "marts", sql="select 1 as x", description="C", parse=True
                )

        assert schema.read_bytes() == text.encode("utf-8")

    def test_a_failed_change_leaves_what_another_call_saved_for_the_same_model(
        self, tmp_path: Path
    ) -> None:
        schema = _models_project(tmp_path)
        # The other call must be done before the undo starts (that is the case tested), however
        # slow the machine: wait for it as long as it takes, not a fixed moment.
        other = SecondWriter(
            action=lambda: model_service.update_model(
                tmp_path, "ma", sql="select 3 as x\n", description="B", parse=False
            ),
            wait=30,
        )
        parse = _Parse(other)

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back") as failure:
                model_service.update_model(
                    tmp_path, "ma", sql="select 2 as x\n", description="A", parse=True
                )
        other.finish()

        assert parse.other_finished_during_parse is True
        assert _entries(schema)["ma"].get("description") == "B"
        written = (_marts(tmp_path) / "ma.sql").read_text(encoding="utf-8")
        assert "select 3 as x" in written and "select 2 as x" not in written
        assert "another call changed it" in str(failure.value)

    def test_the_undo_of_the_sql_cannot_overwrite_what_another_call_saves_while_it_runs(
        self, tmp_path: Path
    ) -> None:
        """The undo checks the SQL file, then writes it back: no other write may land between."""
        _models_project(tmp_path)
        sql_path = _marts(tmp_path) / "ma.sql"
        other = SecondWriter(
            action=lambda: model_service.update_model(
                tmp_path, "ma", sql="select 3 as x\n", parse=False
            )
        )
        parse = _Parse(SecondWriter(action=lambda: None))
        real_write = model_snapshot.write_bytes_atomic

        def write_back(path: Path, data: bytes) -> None:
            if path == sql_path:
                other.start_and_wait_a_moment()  # a call that saves after the check
            real_write(path, data)

        with (
            patch.object(model_service, "parse_project", parse),
            patch.object(model_snapshot, "write_bytes_atomic", write_back),
        ):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(tmp_path, "ma", sql="select 2 as x\n", parse=True)
        other.finish()

        written = sql_path.read_text(encoding="utf-8")
        assert "select 3 as x" in written and "select 1 as x" not in written

    def test_a_failed_docs_change_leaves_the_sql_another_call_saved(self, tmp_path: Path) -> None:
        """A change of the docs only never writes the model's SQL file back."""
        schema = _models_project(tmp_path)
        sql_path = _marts(tmp_path) / "ma.sql"
        other = SecondWriter(
            action=lambda: model_service.update_model(
                tmp_path, "ma", sql="select 3 as x\n", parse=False
            ),
            wait=30,
        )
        parse = _Parse(other)

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.update_model(tmp_path, "ma", description="A", parse=True)
        other.finish()

        assert parse.other_finished_during_parse is True
        assert "select 3 as x" in sql_path.read_text(encoding="utf-8")
        assert "description" not in _entries(schema)["ma"]

    def test_a_refused_read_while_the_sql_is_written_never_leaves_it_undone(
        self, tmp_path: Path
    ) -> None:
        """A read of the new SQL file refused (a virus scanner holding it) is no reason to keep
        the new SQL when the change then fails: the undo still puts the old SQL back."""
        _models_project(tmp_path)
        sql_path = _marts(tmp_path) / "ma.sql"
        parse = _Parse(SecondWriter(action=lambda: None))
        real_snapshot_write = model_snapshot.FileSnapshot.write
        real_atomic, real_read = model_snapshot.write_text_atomic, Path.read_bytes
        writing, replaced = threading.Event(), threading.Event()
        refused: list[Path] = []

        def snapshot_write(snap: model_snapshot.FileSnapshot, path: Path, text: str) -> None:
            writing.set()
            try:
                real_snapshot_write(snap, path, text)
            finally:
                writing.clear()

        def atomic(path: Path, text: str) -> None:
            real_atomic(path, text)
            replaced.set()

        def read_bytes(self: Path) -> bytes:
            if self == sql_path and writing.is_set() and replaced.is_set() and not refused:
                refused.append(self)
                raise PermissionError(32, "The process cannot access the file")
            return real_read(self)

        with (
            patch.object(model_service, "parse_project", parse),
            patch.object(model_snapshot.FileSnapshot, "write", snapshot_write),
            patch.object(model_snapshot, "write_text_atomic", atomic),
            patch.object(Path, "read_bytes", read_bytes),
        ):
            with pytest.raises((ModelServiceError, PermissionError)):
                model_service.update_model(tmp_path, "ma", sql="select 2 as x\n", parse=True)

        assert sql_path.read_text(encoding="utf-8") == "select 1 as x\n"

    def test_a_stop_right_after_the_sql_is_written_is_undone(self, tmp_path: Path) -> None:
        """Ctrl+C (or any error) once the file is replaced still puts the old SQL back."""

        class Stopped(BaseException):
            pass

        _models_project(tmp_path)
        sql_path = _marts(tmp_path) / "ma.sql"
        real_atomic = model_snapshot.write_text_atomic

        def atomic_then_stop(path: Path, text: str) -> None:
            real_atomic(path, text)
            raise Stopped

        with patch.object(model_snapshot, "write_text_atomic", atomic_then_stop):
            with pytest.raises(Stopped):
                model_service.update_model(tmp_path, "ma", sql="select 2 as x\n", parse=False)

        assert sql_path.read_text(encoding="utf-8") == "select 1 as x\n"

    def test_a_failed_create_removes_only_its_own_entry(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path)
        other = SecondWriter(action=_update(tmp_path, "mb", "B"), wait=30)
        parse = _Parse(other)

        with patch.object(model_service, "parse_project", parse):
            with pytest.raises(ModelServiceError, match="rolled back"):
                model_service.create_model(
                    tmp_path, "mc", "marts", sql="select 1 as x", description="C", parse=True
                )
        other.finish()

        entries = _entries(schema)
        assert set(entries) == {"ma", "mb"}
        assert entries["mb"].get("description") == "B"
        assert not (_marts(tmp_path) / "mc.sql").exists()

    def test_a_remove_that_cannot_delete_the_sql_puts_back_only_its_entry(
        self, tmp_path: Path
    ) -> None:
        schema = _models_project(tmp_path)
        other = SecondWriter(action=_update(tmp_path, "mb", "B"), wait=30)
        sql_path = _marts(tmp_path) / "ma.sql"
        real_unlink = Path.unlink

        def unlink(self: Path, *args: Any, **kwargs: Any) -> None:
            if self == sql_path:
                assert other.start_and_wait_a_moment()  # the docs lock is not held here
                raise OSError("read-only file system")
            real_unlink(self, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            with pytest.raises(OSError, match="read-only"):
                model_service.remove_model(tmp_path, "ma", drop_table=False, force=True)
        other.finish()

        entries = _entries(schema)
        assert set(entries) == {"ma", "mb"}
        assert entries["mb"].get("description") == "B"
