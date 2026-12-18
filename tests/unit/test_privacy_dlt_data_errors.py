"""tests/unit/test_privacy_dlt_data_errors.py

dlt errors that quote a row's values (schema contract, coercion): real dlt runs, the value reaches no stored, sent or printed text.
"""

from __future__ import annotations

import importlib
import json
import logging
import types
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import dlt
import pytest
from rich.console import Console

from dango.config.models import DataSource, DltNativeConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync
from tests.factories.dlt_state_projects import isolate_home

pytestmark = pytest.mark.unit

CANARY = "dlt.cell.canary@example.com"
NAME = "people"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("NORMALIZE__WORKERS", raising=False)


def contract_source(bad: bool) -> Any:
    """`customers` keyed by email with a frozen data type contract; `bad` changes one type."""

    @dlt.resource(name="customers", primary_key="email", write_disposition="merge")
    def customers() -> Any:
        yield [{"email": CANARY, "score": "high" if bad else 5}]

    @dlt.source(name=NAME, schema_contract={"data_type": "freeze"})
    def _src() -> Any:
        return customers

    return _src()


def coerce_source() -> Any:
    """`orders.amount` holds an email; its variant column is hinted bigint, so dlt cannot coerce."""
    hints = {"amount": {"data_type": "bigint"}, "amount__v_text": {"data_type": "bigint"}}

    @dlt.resource(name="orders", columns=hints)
    def orders() -> Any:
        yield [{"id": 1, "amount": 5}, {"id": 2, "amount": CANARY}]

    @dlt.source(name=NAME)
    def _src() -> Any:
        return orders

    return _src()


def native_config() -> DataSource:
    native = DltNativeConfig(source_module="fixture_module", source_function="make")
    return DataSource(name=NAME, type=SourceType.DLT_NATIVE, dlt_native=native)


def run(root: Path, make: Any, *, through_run_sync: bool = False) -> tuple[dict[str, Any], str]:
    """One sync of the source `make()` returns; the result and everything printed."""
    module = types.SimpleNamespace(make=make)
    real_import = importlib.import_module

    def _import(name: str, *args: Any, **kwargs: Any) -> Any:
        return module if name == "fixture_module" else real_import(name, *args, **kwargs)

    printed = StringIO()
    with (
        patch("dango.ingestion.dlt_runner.importlib.import_module", side_effect=_import),
        patch("dango.ingestion.dlt_runner.console", Console(file=printed, width=300)),
        patch("dango.ingestion.dlt_runner.time.sleep"),
    ):
        if through_run_sync:
            result: dict[str, Any] = run_sync(root, [native_config()], skip_dbt=True)
        else:
            result = DltPipelineRunner(root).run_source(native_config())
    return result, printed.getvalue()


def stored(root: Path) -> dict[str, str]:
    def read(path: Path) -> str:
        return path.read_text(encoding="utf-8") if path.exists() else ""

    return {
        "history": read(root / ".dango" / "history" / f"{NAME}.json"),
        "activity log": read(root / ".dango" / "logs" / "activity.jsonl"),
    }


def assert_no_canary(sinks: dict[str, str]) -> None:
    for sink, text in sinks.items():
        assert CANARY not in text, f"the row value reached the {sink}"


def test_schema_contract_violation_reaches_no_sink(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    assert run(tmp_path, lambda: contract_source(False))[0]["status"] == "success"
    result, printed = run(tmp_path, lambda: contract_source(True))
    assert result["status"] == "failed"
    assert_no_canary(
        {"result": result["error"], "terminal": printed, "log records": caplog.text}
        | stored(tmp_path)
    )
    for part in ("customers", "score__v_text", "data_type", "freeze"):
        assert part in result["error"], part
    assert f"dango sync {NAME}" in result["error"]  # dlt's advice still becomes Dango's


def test_coercion_failure_reaches_no_sink(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    result, printed = run(tmp_path, coerce_source)
    assert result["status"] == "failed"
    assert_no_canary(
        {"result": result["error"], "terminal": printed, "log records": caplog.text}
        | stored(tmp_path)
    )
    for part in ("orders", "amount__v_text", "text", "bigint"):
        assert part in result["error"], part


def test_run_sync_summary_read_by_the_scheduler_has_no_value(tmp_path: Path) -> None:
    """The scheduled sync reads `failed_sources[].error` back from the sync status file."""
    run(tmp_path, lambda: contract_source(False))
    summary, _printed = run(tmp_path, lambda: contract_source(True), through_run_sync=True)
    assert summary["failed_count"] == 1
    assert_no_canary({"summary": json.dumps(summary, default=str)})


def test_normalize_in_worker_processes_reaches_no_sink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With normalize workers the typed error stays in the worker: only dlt's job message is left."""
    monkeypatch.setenv("NORMALIZE__WORKERS", "2")
    result, printed = run(tmp_path, coerce_source)
    assert result["status"] == "failed"
    assert_no_canary({"result": result["error"], "terminal": printed} | stored(tmp_path))
    for part in ("orders", "amount__v_text"):
        assert part in result["error"], part


@pytest.mark.parametrize(
    "text",
    [
        "In schema `s`: In Table: `t` Column: `c` . Contract on `columns` with "
        f"`contract_mode=freeze` is violated. Offending data item: email: {CANARY}",
        f"Cannot coerce type `text` to `bigint` for value `{CANARY}` in table `t` column `c`",
        f"Pipeline execution failed at `step=normalize` ... Offending data item: id: {CANARY}",
    ],
    ids=["contract-text", "coerce-text", "unknown-shape"],
)
def test_error_text_alone_is_described_without_the_value(text: str) -> None:
    from dango.utils.dlt_data_error_text import describe_dlt_data_error

    described = describe_dlt_data_error(text)
    assert described is not None
    assert CANARY not in described


def test_other_errors_keep_their_text() -> None:
    from dango.utils.dlt_data_error_text import describe_dlt_data_error

    assert describe_dlt_data_error(RuntimeError("Server error 503 from host")) is None


def test_registry_source_contract_violation_reaches_no_sink(tmp_path: Path) -> None:
    """The other sync method (`_run_dlt_source`, registry-style sources) words it the same way."""
    runner = DltPipelineRunner(tmp_path)
    config = DataSource(name=NAME, type=SourceType.CHESS)
    meta = {"dlt_package": "fixture", "dlt_function": "fixture_func"}
    results = []
    printed = StringIO()
    for bad in (False, True):
        with (
            patch("dango.ingestion.dlt_runner.get_source_metadata", return_value=meta),
            patch.object(runner, "_build_source_config", return_value={}),
            patch.object(runner, "_load_dlt_source", return_value=contract_source(bad)),
            patch.object(runner, "_check_oauth_token_expiry", return_value=None),
            patch.object(runner, "_inject_oauth_credentials", side_effect=lambda t, k: k),
            patch("dango.ingestion.dlt_runner.console", Console(file=printed, width=300)),
            patch("dango.ingestion.dlt_runner.time.sleep"),
        ):
            results.append(runner.run_source(config))
    assert [r["status"] for r in results] == ["success", "failed"]
    assert_no_canary(
        {"result": results[1]["error"], "terminal": printed.getvalue()} | stored(tmp_path)
    )
    assert "customers" in results[1]["error"]
