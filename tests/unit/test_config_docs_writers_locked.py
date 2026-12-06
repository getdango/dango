"""tests/unit/test_config_docs_writers_locked.py

The dbt docs files (`marts/schema.yml`, `stg_<source>.yml`, ...) hold the entries of many models, and
the MCP doc tools, the column sync after a build, the post-sync test enrichment and the rollback of
a failed `update_model` all write them. Each of them must read, change and write inside one config
transaction, and none may hold the lock across a slow step (the warehouse lookups, `dbt parse`).
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from dango.cli.schema_manager import SchemaManager
from dango.config.transaction import config_transaction
from dango.transformation import model_docs, model_service
from dango.transformation.model_common import ModelServiceError
from dango.utils.generated_file_hashes import record_current
from tests.unit.config_race_helpers import SecondWriter
from tests.unit.test_web_secrets import HEADERS, _setup_admin_client

pytestmark = pytest.mark.unit


def _marts(root: Path) -> Path:
    return root / "dbt" / "models" / "marts"


def _models_project(
    root: Path, models: tuple[str, ...] = ("ma", "mb"), *, schema: bool = True
) -> Path:
    """A project folder with one SQL file per model and (optionally) a marts/schema.yml."""
    (root / ".dango").mkdir(parents=True, exist_ok=True)
    _marts(root).mkdir(parents=True, exist_ok=True)
    for name in models:
        (_marts(root) / f"{name}.sql").write_text("select 1 as x\n", encoding="utf-8")
    if schema:
        docs = {"version": 2, "models": [{"name": name} for name in models]}
        (_marts(root) / "schema.yml").write_text(yaml.safe_dump(docs), encoding="utf-8")
    return _marts(root) / "schema.yml"


def _take_the_lock(root: Path) -> None:
    """What any other config writer does first; it only gets through while the lock is free."""
    with config_transaction(root):
        pass


def _entries(path: Path) -> dict[str, dict[str, Any]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {m["name"]: m for m in data["models"]}


# ---------------------------------------------------------------------------
# The column sync after a dbt build (SchemaManager._update_schema_for_model)
# ---------------------------------------------------------------------------


def _schema_manager(root: Path) -> SchemaManager:
    manager = SchemaManager(root, root / "x.duckdb")
    manager._introspect_model_columns = lambda model, layer: [  # type: ignore[method-assign]
        {"name": "c1", "type": "INTEGER"}
    ]
    return manager


def _race_sync_and_doc_tool(root: Path) -> bool:
    """Run the column sync for ma and a doc write for mb at once; True if either was lost."""
    schema = _models_project(root)
    manager = _schema_manager(root)
    threads = [
        threading.Thread(target=manager._update_schema_for_model, args=("ma", "marts")),
        threading.Thread(
            target=model_docs.upsert_model_docs,
            args=(root, "marts", "mb"),
            kwargs={"description": "agent"},
        ),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    entries = _entries(schema)
    return entries["mb"].get("description") != "agent" or not entries["ma"].get("columns")


class TestColumnSyncKeepsParallelDocs:
    def test_a_doc_saved_while_the_sync_runs_is_kept(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path)
        manager = _schema_manager(tmp_path)
        second = SecondWriter(
            action=lambda: model_docs.upsert_model_docs(
                tmp_path, "marts", "mb", description="agent"
            )
        )
        real = manager._load_schema_yml

        def read_then_second_writer(path: Path) -> Any:
            data = real(path)
            second.start_and_wait_a_moment()
            return data

        with patch.object(manager, "_load_schema_yml", read_then_second_writer):
            assert manager._update_schema_for_model("ma", "marts") is True
        second.finish()

        entries = _entries(schema)
        assert entries["mb"].get("description") == "agent"
        assert [c["name"] for c in entries["ma"]["columns"]] == ["c1"]

    def test_thirty_runs_of_sync_and_doc_tool_lose_nothing(self, tmp_path: Path) -> None:
        lost = sum(_race_sync_and_doc_tool(tmp_path / f"p{i}") for i in range(30))
        assert lost == 0

    def test_the_warehouse_lookup_runs_before_the_lock_is_taken(self, tmp_path: Path) -> None:
        _models_project(tmp_path)
        manager = SchemaManager(tmp_path, tmp_path / "x.duckdb")
        second = SecondWriter(action=lambda: _take_the_lock(tmp_path))
        free_during_lookup: list[bool] = []

        def lookup(model: str, layer: str) -> list[dict[str, str]]:
            free_during_lookup.append(second.start_and_wait_a_moment())
            return [{"name": "c1", "type": "INTEGER"}]

        manager._introspect_model_columns = lookup  # type: ignore[method-assign]
        manager._update_schema_for_model("ma", "marts")
        second.finish()

        assert free_during_lookup == [True]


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
        other = SecondWriter(action=_update(tmp_path, "mb", "B"))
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
        other = SecondWriter(action=_update(tmp_path, "mb", "B"))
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

    def test_a_failed_create_removes_only_its_own_entry(self, tmp_path: Path) -> None:
        schema = _models_project(tmp_path)
        other = SecondWriter(action=_update(tmp_path, "mb", "B"))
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
        other = SecondWriter(action=_update(tmp_path, "mb", "B"))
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


# ---------------------------------------------------------------------------
# Post-sync test enrichment of stg_<source>.yml
# ---------------------------------------------------------------------------


def _staging_file(root: Path) -> Path:
    (root / ".dango").mkdir(exist_ok=True)
    staging = root / "dbt" / "models" / "staging"
    staging.mkdir(parents=True)
    data = {
        "version": 2,
        "models": [
            {"name": "stg_shopify__orders", "columns": [{"name": "id", "tests": ["unique"]}]}
        ],
    }
    path = staging / "stg_shopify.yml"
    path.write_text("# Auto-generated by Dango\n" + yaml.dump(data, sort_keys=False), "utf-8")
    record_current(root, path)
    return path


def _profiling_connection(columns: list[str]) -> MagicMock:
    conn = MagicMock()
    conn.execute.return_value.fetchall.return_value = [(c,) for c in columns]
    conn.__enter__ = MagicMock(return_value=conn)
    conn.__exit__ = MagicMock(return_value=False)
    return conn


class TestStagingEnrichmentKeepsParallelDocs:
    def test_a_doc_saved_while_the_tests_are_added_is_kept(self, tmp_path: Path) -> None:
        import dango.utils.post_sync as post_sync

        path = _staging_file(tmp_path)
        second = SecondWriter(
            action=lambda: model_docs.upsert_model_docs(
                tmp_path, "staging", "stg_shopify__refunds", description="agent"
            )
        )
        real = post_sync.inferred_not_null_test

        def add_test_then_second_writer(column: str) -> Any:
            test = real(column)  # the read is done; the file is written right after this
            second.start_and_wait_a_moment()
            return test

        with (
            patch.object(post_sync, "connect", return_value=_profiling_connection(["id"])),
            patch.object(post_sync, "inferred_not_null_test", add_test_then_second_writer),
        ):
            post_sync._enrich_staging_tests(tmp_path, ["shopify"])
        second.finish()

        entries = _entries(path)
        assert entries["stg_shopify__refunds"].get("description") == "agent"
        assert "not_null" in entries["stg_shopify__orders"]["columns"][0]["tests"]

    def test_the_profiling_queries_run_before_the_lock_is_taken(self, tmp_path: Path) -> None:
        import dango.utils.post_sync as post_sync

        _staging_file(tmp_path)
        second = SecondWriter(action=lambda: _take_the_lock(tmp_path))
        free_during_query: list[bool] = []
        conn = _profiling_connection(["id"])
        real_execute = conn.execute

        def execute(*args: Any, **kwargs: Any) -> Any:
            free_during_query.append(second.start_and_wait_a_moment())
            return real_execute(*args, **kwargs)

        conn.execute = execute
        with patch.object(post_sync, "connect", return_value=conn):
            post_sync._enrich_staging_tests(tmp_path, ["shopify"])
        second.finish()

        assert free_during_query == [True]


# ---------------------------------------------------------------------------
# The web secrets save runs off the event loop
# ---------------------------------------------------------------------------


class TestWebSaveWaitsOffTheEventLoop:
    def test_another_request_is_answered_while_a_save_waits_for_the_lock(
        self, tmp_path: Path
    ) -> None:
        import httpx

        (tmp_path / ".dango").mkdir()
        client, _ = _setup_admin_client(tmp_path)
        app = client.app

        @app.get("/ping")  # type: ignore[attr-defined]
        async def ping() -> dict[str, bool]:
            return {"ok": True}

        held, release = threading.Event(), threading.Event()

        def hold_the_lock() -> None:
            with config_transaction(tmp_path):
                held.set()
                release.wait(30)

        holder = threading.Thread(target=hold_the_lock, daemon=True)
        holder.start()
        assert held.wait(10)
        # a loop blocked by the save would answer the ping only after the lock is let go
        threading.Timer(2.5, release.set).start()

        async def run() -> tuple[float, int]:
            transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
                started = time.monotonic()
                save = asyncio.create_task(
                    http.post("/api/secrets", json={"key": "K", "value": "v"}, headers=HEADERS)
                )
                await asyncio.sleep(0.3)
                pong = await http.get("/ping")
                answered_after = time.monotonic() - started
                assert pong.status_code == 200
                response = await save
                return answered_after, response.status_code

        try:
            answered_after, status = asyncio.run(run())
        finally:
            release.set()
            holder.join(10)

        assert status == 200
        assert answered_after < 1.5, f"the ping waited {answered_after:.1f}s: the loop was blocked"
        assert "K=v" in (tmp_path / ".env").read_text(encoding="utf-8")
