"""tests/unit/test_run_packages.py

The pure parts of `run_packages`: telling older packages apart by load id, and the fallback to the
run's combined count when per-package counts or the waiting packages cannot be read. The real-dlt
cases are in test_pending_packages_per_package.py.
"""

from __future__ import annotations

from typing import Any

import pytest

from dango.ingestion.run_packages import made_before, rows_after_load

pytestmark = pytest.mark.unit


def test_made_before_keeps_ids_that_are_not_times_as_older():
    assert made_before(frozenset({"10.5", "20.5", "not-a-time"}), 15.0) == {"10.5", "not-a-time"}
    assert made_before(None, 15.0) is None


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
