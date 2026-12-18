"""tests/unit/test_sync_history_staging_failure.py

A sync whose data loaded but whose staging models could not be generated says so in its history.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from dango.config.models import CSVSourceConfig, DataSource, SourceType
from dango.ingestion.dlt_runner import run_sync
from dango.utils.sync_history import load_sync_history

pytestmark = pytest.mark.unit

SECRET = "s3cr3t-value-for-test"


def _source(root: Path, name: str) -> DataSource:
    folder = root / "data" / "uploads" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "a.csv").write_text("id,item\n1,a\n2,b\n", encoding="utf-8")
    cfg = CSVSourceConfig(directory=folder, file_pattern="*.csv")
    return DataSource(name=name, type=SourceType.CSV, csv=cfg)


def _sync(root: Path, sources: list[DataSource], gen_errors: list[dict[str, Any]]) -> dict:
    summary = {"generated": [], "skipped": [], "errors": gen_errors, "source_notices": []}
    summary["source_notices"] = [{"source": e["source"], "error": e["error"]} for e in gen_errors]
    with (
        patch(
            "dango.transformation.generator.DbtModelGenerator.generate_all_models",
            return_value=summary,
        ),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value={}),
    ):
        return run_sync(root, sources, skip_dbt=True)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / ".dango").mkdir(parents=True)
    (project / ".env").write_text(f"MY_TOKEN={SECRET}\n", encoding="utf-8")
    return project


def test_a_failed_staging_generation_is_in_the_history_entry(root: Path) -> None:
    orders = _source(root, "orders")

    summary = _sync(root, [orders], [{"source": "orders", "error": "bad endpoint name"}])

    assert summary["success_sources"] == ["orders"]  # the data did load
    entry = load_sync_history(root, "orders", limit=1)[0]
    assert entry["status"] == "success"
    assert "bad endpoint name" in entry["staging_error"]
    assert summary["staging_errors"] == [
        {"source": "orders", "error": entry["staging_error"]},
    ]


def test_only_the_source_whose_generation_failed_is_marked(root: Path) -> None:
    orders, items = _source(root, "orders"), _source(root, "items")

    summary = _sync(root, [orders, items], [{"source": "items", "error": "boom"}])

    assert "staging_error" not in load_sync_history(root, "orders", limit=1)[0]
    assert "boom" in load_sync_history(root, "items", limit=1)[0]["staging_error"]
    assert [e["source"] for e in summary["staging_errors"]] == ["items"]


def test_a_clean_generation_records_no_staging_error(root: Path) -> None:
    orders = _source(root, "orders")

    summary = _sync(root, [orders], [])

    assert "staging_error" not in load_sync_history(root, "orders", limit=1)[0]
    assert summary["staging_errors"] == []


def test_the_stored_staging_error_masks_project_secrets(root: Path) -> None:
    orders = _source(root, "orders")

    summary = _sync(root, [orders], [{"source": "orders", "error": f"token {SECRET} refused"}])

    stored = (root / ".dango" / "history" / "orders.json").read_text(encoding="utf-8")
    assert SECRET not in stored
    assert SECRET not in str(summary["staging_errors"])
    assert "refused" in load_sync_history(root, "orders", limit=1)[0]["staging_error"]


def test_the_stored_staging_error_is_cut_to_a_bounded_length(root: Path) -> None:
    orders = _source(root, "orders")

    _sync(root, [orders], [{"source": "orders", "error": "x" * 5000}])

    assert len(load_sync_history(root, "orders", limit=1)[0]["staging_error"]) <= 500
