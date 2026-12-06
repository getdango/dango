"""tests/unit/test_possible_duplicates_upsert.py

Merge sources that send the same ids again: an upsert table stays warned; other strategies as now.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_cases as fc
from tests.factories import nested_log_scenarios as nested
from tests.unit.test_possible_duplicates_kill import kill, record
from tests.unit.test_possible_duplicates_merge import (
    doubled,
    message_query,
    prepared,
    run_query,
    step,
)

pytestmark = pytest.mark.unit

UPSERT = "native-nested-upsert-resend"
KILLED_TABLES = ["log", "log__tags"]


def warned_exactly_where_doubled(project: Path) -> dict[str, set[str]]:
    """Assert the warning names exactly the doubled tables and each query finds those rows."""
    twice = doubled(project)
    saved = record(project)
    warned = set(saved["tables"]) if saved else set()
    assert warned == set(twice), f"doubled: {sorted(twice)}, warned: {sorted(warned)}"
    for table in warned:
        found = run_query(project, message_query(project, table))
        assert set(found) == twice[table]
        assert set(found.values()) == {2}
    return twice


@pytest.mark.parametrize("table", KILLED_TABLES)
@pytest.mark.parametrize("name", sorted(nested.RESEND))
def test_next_sync_sends_the_same_ids_again(tmp_path: Path, name: str, table: str) -> None:
    # The next sync loads the resumed package and a new one with the same ids, in one load
    project = prepared(tmp_path, name)
    kill(project, name, table, "run", workers=1)

    step(project, name)

    twice = warned_exactly_where_doubled(project)
    if name == UPSERT:
        # dlt's upsert rewrites both copies (new load id, new parent id): they must stay warned
        assert table in twice


@pytest.mark.parametrize("table", KILLED_TABLES)
def test_upsert_warning_stays_over_later_syncs(tmp_path: Path, table: str) -> None:
    disposition = nested.RESEND[UPSERT]
    project = prepared(tmp_path, UPSERT)
    kill(project, UPSERT, table, "run", workers=1)

    # A sync with nothing new loads only the resumed package
    with fc.in_project(project):
        assert nested.resend(project, [], "b", disposition)["status"] == "success"
    assert table in warned_exactly_where_doubled(project)

    # A later sync sends the same ids again
    with fc.in_project(project):
        assert nested.resend(project, nested.NOW, "c", disposition)["status"] == "success"
    assert table in warned_exactly_where_doubled(project)


def merge(strategy: str) -> dict[str, str]:
    return {"disposition": "merge", "strategy": strategy}


# (strategy when killed, killed table): cases whose doubles reach the final table
SWITCHED = [("delete-insert", "log"), ("insert-only", "log"), ("insert-only", "log__tags")]


@pytest.mark.parametrize(("first", "table"), SWITCHED)
def test_table_switched_to_upsert_stays_warned_for_good(
    tmp_path: Path, first: str, table: str
) -> None:
    name = f"native-nested-{first}-resend"
    project = prepared(tmp_path, name)
    kill(project, name, table, "run", workers=1)
    with fc.in_project(project):
        assert nested.resend(project, [], "b", merge(first))["status"] == "success"
    assert table in warned_exactly_where_doubled(project)

    # The user switches the table to upsert; the next sync sends the same ids again
    with fc.in_project(project):
        assert nested.resend(project, nested.NOW, "c", merge("upsert"))["status"] == "success"
    assert table in warned_exactly_where_doubled(project)
    saved = record(project)
    assert table in saved["whole"] and table not in saved["verify"]

    # Switched back, a sync that touches no ids must not bring the narrowed query back
    with fc.in_project(project):
        assert nested.resend(project, [], "d", merge(first))["status"] == "success"
    assert table in warned_exactly_where_doubled(project)
