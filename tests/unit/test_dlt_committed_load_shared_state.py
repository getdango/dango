"""tests/unit/test_dlt_committed_load_shared_state.py

A failure after a committed load, for sources that keep state beside their resources' state
(``dlt.current.source_state()``). For a built-in connector the old state is restored when that state
changed during a run that loads a replace table; a `dlt_native` source always restores it, as before.
A restore after committed rows that a re-read would store twice stops plain syncs (N7); these tests
take the stop away (the way on without a full refresh) to show which state was kept.
Real dlt + DuckDB, both sync methods; zendesk and pipedrive run against canned HTTP replies.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import dlt
import pytest

from dango.ingestion.committed_load import RunLoad
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.ingestion.dlt_sources.pipedrive import pipedrive_source
from dango.ingestion.dlt_sources.zendesk import zendesk_support
from dango.ingestion.dlt_sources.zendesk.helpers.credentials import ZendeskCredentialsToken
from tests.factories.connector_contract import FakeHttp
from tests.factories.empty_guard_runs import METHODS, ids, sync, take_stop

pytestmark = pytest.mark.unit

NAME = "ev"


@pytest.fixture(autouse=True)
def _isolate_dlt_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DLT_DATA_DIR", str(tmp_path / "dlt_data"))


def source(count: int, *, key: str | None = None, table: str = "replace") -> Any:
    """`events` (append + incremental) and `batch`, which reads from its own saved position.

    The position of `batch` is in ``source_state(key)``. `table` is its write disposition.
    """

    @dlt.resource(name="events", write_disposition="append")
    def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from [{"id": i} for i in range(1, count + 1)]

    @dlt.resource(name="batch", write_disposition=table)
    def batch() -> Any:
        state = dlt.current.source_state(key)
        rows = [{"id": i} for i in range(state.get("last", 0) + 1, count + 1)]
        if rows:
            state["last"] = count
        yield from rows

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [events, batch]

    return _src()


def constant_state(count: int) -> Any:
    """Writes the same value beside the resources on every run, next to a replace table."""

    @dlt.resource(name="events", write_disposition="append")
    def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from [{"id": i} for i in range(1, count + 1)]

    @dlt.resource(name="batch", write_disposition="replace")
    def batch() -> Any:
        dlt.current.source_state().setdefault("labels", {})["1"] = "one"
        yield {"id": 1}

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [events, batch]

    return _src()


def no_state_beside(count: int) -> Any:
    """An append table next to a replace table; nothing is written beside the resources."""

    @dlt.resource(name="events", write_disposition="append")
    def events(id: Any = dlt.sources.incremental("id", initial_value=0)) -> Any:
        yield from [{"id": i} for i in range(1, count + 1)]

    @dlt.resource(name="batch", write_disposition="replace")
    def batch() -> Any:
        yield {"id": 1}

    @dlt.source(name=NAME)
    def _src() -> Any:
        return [events, batch]

    return _src()


def run(runner: DltPipelineRunner, method: str, src: Any) -> dict[str, Any]:
    return sync(runner, method, NAME, src)


def run_then_fail(runner: DltPipelineRunner, method: str, src: Any) -> None:
    """A sync that fails after its load has committed."""
    with (
        patch.object(DltPipelineRunner, "_extract_load_stats", side_effect=RuntimeError("post")),
        pytest.raises(RuntimeError, match="post"),
    ):
        run(runner, method, src)


@pytest.mark.parametrize("method", METHODS)
class TestStateBesideTheResources:
    @pytest.mark.parametrize("key", [None, "elsewhere"], ids=["own source", "another key"])
    def test_changed_beside_a_replace_table_restores(
        self, tmp_path: Path, method: str, key: str | None
    ) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert run(runner, method, source(3, key=key))["status"] == "success"
        run_then_fail(runner, method, source(5, key=key))

        take_stop(runner, NAME)
        assert run(runner, method, source(7, key=key))["status"] == "success"
        assert ids(runner, NAME, "batch") == [4, 5, 6, 7]  # the failed run's rows are not skipped

    def test_changed_on_a_first_ever_sync_restores(self, tmp_path: Path, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        run_then_fail(runner, method, source(3))
        take_stop(runner, NAME)
        assert run(runner, method, source(5))["status"] == "success"
        assert ids(runner, NAME, "batch") == [1, 2, 3, 4, 5]

    def test_changed_without_a_replace_table_is_kept(self, tmp_path: Path, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert run(runner, method, source(3, table="append"))["status"] == "success"
        run_then_fail(runner, method, source(5, table="append"))

        if method == "native":
            take_stop(runner, NAME)
        assert run(runner, method, source(6, table="append"))["status"] == "success"
        again = [4, 5] if method == "native" else []  # a user's own source restores as before
        assert ids(runner, NAME, "events") == sorted([1, 2, 3, 4, 5, 6, *again])
        assert ids(runner, NAME, "batch") == sorted([1, 2, 3, 4, 5, 6, *again])

    def test_unchanged_beside_a_replace_table_is_kept(self, tmp_path: Path, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        assert run(runner, method, constant_state(3))["status"] == "success"
        run_then_fail(runner, method, constant_state(5))

        if method == "native":
            take_stop(runner, NAME)
        assert run(runner, method, constant_state(6))["status"] == "success"
        again = [4, 5] if method == "native" else []
        assert ids(runner, NAME, "events") == sorted([1, 2, 3, 4, 5, 6, *again])

    def test_none_at_all_on_a_first_ever_sync_is_kept(self, tmp_path: Path, method: str) -> None:
        runner = DltPipelineRunner(tmp_path)
        run_then_fail(runner, method, no_state_beside(3))
        if method == "native":
            take_stop(runner, NAME)
        assert run(runner, method, no_state_beside(5))["status"] == "success"
        again = [1, 2, 3] if method == "native" else []
        assert ids(runner, NAME, "events") == sorted([1, 2, 3, 4, 5, *again])


@pytest.mark.parametrize("readable", [True, False], ids=["readable", "unreadable at the start"])
def test_state_that_could_not_be_read_claims_nothing(tmp_path: Path, readable: bool) -> None:
    runner = DltPipelineRunner(tmp_path)
    src = no_state_beside(3)
    assert run(runner, "dlt", src)["status"] == "success"
    pipeline = dlt.attach(NAME)

    run_load = RunLoad(src, frozenset(), pipeline if readable else object(), shipped=True)
    run_load.normalized(frozenset({"1"}))
    run_load.loaded(
        SimpleNamespace(load_packages=[SimpleNamespace(load_id="1", state="loaded", jobs={})])
    )
    assert run_load.committed(pipeline) is readable


def fake_api(upstream: dict[str, int]) -> FakeHttp:
    """Zendesk and pipedrive replies: `rows` data rows and `options` choices of one custom field."""

    def rows() -> range:
        return range(1, upstream["rows"] + 1)

    def day(i: int) -> str:
        return f"2026-01-{i:02d}T00:00:00Z"

    def ticket_fields(_request: Any) -> Any:
        options = [{"name": f"o{i}", "value": f"v{i}"} for i in range(upstream["options"])]
        field = {"id": 7, "title": "Plan", "type": "tagger", "custom_field_options": options}
        return {"ticket_fields": [field], "next_page": None}

    def tickets(_request: Any) -> Any:
        found = [
            {
                "id": i,
                "updated_at": day(i),
                "created_at": day(1),
                "due_at": None,
                "custom_fields": [{"id": 7, "value": "v0"}],
                "fields": [],
            }
            for i in rows()
        ]
        return {"tickets": found, "end_of_stream": True}

    def ticket_events(_request: Any) -> Any:
        found = [{"id": i, "timestamp": 1_767_000_000 + i} for i in rows()]
        return {"ticket_events": found, "end_of_stream": True}

    def pipedrive_fields(_request: Any) -> Any:
        options = [{"id": i, "label": f"l{i}"} for i in range(1, upstream["options"] + 1)]
        field = {"key": "abc123", "name": "Tier", "edit_flag": True, "field_type": "enum"}
        return {"data": [{**field, "options": options}]}

    def recents(_request: Any) -> Any:
        found = [
            {"item": "person", "id": i, "data": {"id": i, "update_time": day(i)}} for i in rows()
        ]
        return {"data": found}

    http = FakeHttp()
    http.route(r"zendesk\.com/api/v2/ticket_fields\.json", ticket_fields)
    http.route(r"zendesk\.com/api/v2/incremental/tickets", tickets)
    http.route(r"zendesk\.com/api/v2/incremental/ticket_events", ticket_events)
    http.route(r"pipedrive\.com/v1/\w+Fields", pipedrive_fields)
    http.route(r"pipedrive\.com/v1/recents", recents)
    return http


def zendesk() -> Any:
    credentials = ZendeskCredentialsToken(subdomain="acme", email="a@b.invalid", token="t")
    return zendesk_support(credentials=credentials, load_all=False).with_resources(
        "tickets", "ticket_fields", "ticket_events"
    )


def pipedrive() -> Any:
    return pipedrive_source(pipedrive_api_key="x").with_resources(
        "custom_fields_mapping", "persons"
    )


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("field_changed", [False, True], ids=["same fields", "new field option"])
@pytest.mark.parametrize(
    "connector, table, duplicates_on_restore",
    [(zendesk, "ticket_events", True), (pipedrive, "persons", False)],
    ids=["zendesk", "pipedrive"],
)
def test_bundled_connectors(
    tmp_path: Path,
    method: str,
    field_changed: bool,
    connector: Any,
    table: str,
    duplicates_on_restore: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Their field definitions live beside the resources: kept unless a definition changed.

    Run as `dlt_native` they are a user's own source, which always restores.
    A restore reads rows 4 and 5 again: an append table gets them twice, a merge table does not.
    """
    restored = field_changed or method == "native"
    runner = DltPipelineRunner(tmp_path)
    upstream = {"rows": 3, "options": 1}
    with fake_api(upstream).active():
        assert run(runner, method, connector())["status"] == "success"
        upstream.update(rows=5, options=2 if field_changed else 1)
        capsys.readouterr()
        run_then_fail(runner, method, connector())
        out = " ".join(capsys.readouterr().out.split())
        assert ("Keeping pipeline state" in out) is not restored
        if restored and duplicates_on_restore:  # append rows read again: plain syncs stop (N7)
            take_stop(runner, NAME)
        upstream.update(rows=6)
        assert run(runner, method, connector())["status"] == "success"

    again = [4, 5] if restored and duplicates_on_restore else []
    assert ids(runner, NAME, table) == sorted([1, 2, 3, 4, 5, 6, *again])
