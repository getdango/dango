"""tests/unit/test_run_packages.py

The pure parts of `run_packages`: telling older packages apart by load id. The real-dlt cases are
in test_pending_packages_per_package.py.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from dango.ingestion.run_packages import made_before, older_than_run, run_load_ids

pytestmark = pytest.mark.unit


def test_made_before_keeps_ids_that_are_not_times_as_older():
    assert made_before(frozenset({"10.5", "20.5", "not-a-time"}), 15.0) == {"10.5", "not-a-time"}
    assert made_before(None, 15.0) is None


def test_this_runs_load_ids_come_from_dlts_extract_info():
    assert run_load_ids(SimpleNamespace(loads_ids=["2.0", "3.0"])) == {"2.0", "3.0"}
    assert run_load_ids(None) is None
    assert run_load_ids(SimpleNamespace(loads_ids=None)) is None
    assert run_load_ids(SimpleNamespace(loads_ids=[1.0])) is None


def test_older_than_run_prefers_the_load_ids_over_the_clock():
    waiting = frozenset({"10.5", "20.5"})
    assert older_than_run(waiting, frozenset({"20.5"}), started=0.0) == {"10.5"}
    assert older_than_run(waiting, None, started=15.0) == {"10.5"}
    assert older_than_run(None, frozenset({"20.5"}), started=15.0) is None
