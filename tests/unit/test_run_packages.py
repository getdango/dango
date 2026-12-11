"""tests/unit/test_run_packages.py

The pure part of `run_packages`: this run's load ids from dlt's ExtractInfo. The real-dlt cases are
in test_pending_packages_per_package.py.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from dango.ingestion.run_packages import run_load_ids

pytestmark = pytest.mark.unit


def test_this_runs_load_ids_come_from_dlts_extract_info():
    assert run_load_ids(SimpleNamespace(loads_ids=["2.0", "3.0"])) == {"2.0", "3.0"}
    assert run_load_ids(None) is None
    assert run_load_ids(SimpleNamespace(loads_ids=None)) is None
    assert run_load_ids(SimpleNamespace(loads_ids=[1.0])) is None
