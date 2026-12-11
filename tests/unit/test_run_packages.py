"""tests/unit/test_run_packages.py

The pure parts of `run_packages`: this run's load ids from dlt's ExtractInfo, and the fallback to the
run's combined count when per-package counts or the waiting packages cannot be read. The real-dlt
cases are in test_pending_packages_per_package.py.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from dango.ingestion.run_packages import rows_after_load, run_load_ids

pytestmark = pytest.mark.unit


class _Norm:
    row_counts = {"dims": 2, "_dlt_pipeline_state": 1}

    def __init__(self, metrics: Any) -> None:
        self.metrics = metrics


def test_rows_after_load_falls_back_to_the_combined_count():
    """No per-package metrics, or packages that cannot be read: the run's total, as before."""

    class Unreadable:
        def list_normalized_load_packages(self) -> Any:
            raise OSError("disk")

    assert rows_after_load(Unreadable(), _Norm({})) == {"dims": 2}
    assert rows_after_load(Unreadable(), _Norm(None)) == {"dims": 2}
    metrics = {"1.0": [{"table_metrics": {"dims": type("M", (), {"items_count": 0})()}}]}
    assert rows_after_load(Unreadable(), _Norm(metrics)) == {"dims": 2}


def test_this_runs_load_ids_come_from_dlts_extract_info():
    assert run_load_ids(SimpleNamespace(loads_ids=["2.0", "3.0"])) == {"2.0", "3.0"}
    assert run_load_ids(None) is None
    assert run_load_ids(SimpleNamespace(loads_ids=None)) is None
    assert run_load_ids(SimpleNamespace(loads_ids=[1.0])) is None
