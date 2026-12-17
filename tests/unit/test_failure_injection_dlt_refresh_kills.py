"""tests/unit/test_failure_injection_dlt_refresh_kills.py

A dlt full refresh (staged, or replace-only) killed hard (no cleanup runs) at any write loses no
row, and the next sync ends as it would without the kill. The kill happens in a child process.

V4-5: dlt's own save of ``state.json`` is a point too, so the window between the staged swap's
COMMIT and the saved position is covered (a kill there stops plain syncs until the refresh is run
again, which the next sync then does, as the refusal says). The registry method's staged refresh is
killed at every point; the dlt_native method's, and a refresh that starts with a failed load's
package waiting, at every point from the first write before the swap (the code before it is the
same, and covered by the first).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import failure_dlt_scenarios as scenarios
from tests.factories.failure_cases import References, scenario_failures
from tests.factories.failure_injection import KILL, Point, kill_points

pytestmark = pytest.mark.unit

#: The first write of the swap's sequence (the older position record goes first)
SWAP_START = "stale_state.forget_full_refresh|file:unlink"


def swap_window(points: list[Point]) -> list[Point]:
    """The kill points from the first write before the staged swap to the end of the refresh."""
    chosen = kill_points(points)
    start = next(i for i, p in enumerate(chosen) if SWAP_START in p.key)
    return chosen[start:]


CASES = [
    ("dlt-staged-full-refresh", kill_points),
    ("native-replace-full-refresh", kill_points),
    ("native-staged-full-refresh", swap_window),
    ("dlt-staged-full-refresh-waiting", swap_window),
]


@pytest.fixture(scope="module")
def prepared() -> dict[str, References]:
    return {}


@pytest.mark.parametrize(("name", "choose"), CASES, ids=[name for name, _ in CASES])
def test_no_row_is_lost(
    name: str, choose, prepared: dict[str, References], tmp_path_factory: pytest.TempPathFactory
) -> None:
    def workdir(label: str) -> Path:
        return tmp_path_factory.mktemp(label)

    failures, ran = scenario_failures(scenarios, name, KILL, prepared, workdir, choose)
    assert ran >= 6, f"{name}: only {ran} case(s) ran"
    assert not failures, "\n".join(failures)


def test_the_window_after_the_swap_holds_the_state_save(
    prepared: dict[str, References], tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The points V4-1 lacked: dlt's save of the new position after the swap, and the waiting
    packages' drop, both between the swap's COMMIT and the removal of the stop."""
    from tests.factories.failure_cases import references

    name = "dlt-staged-full-refresh-waiting"
    if name not in prepared:
        prepared[name] = references(scenarios.SCENARIOS[name], tmp_path_factory.mktemp(name))
    keys = [p.key for p in swap_window(prepared[name].points)]
    save = "via-dlt:dango.ingestion.refresh_state.adopt_staged_state|file:state.json"
    drop = "dango.ingestion.dlt_runner._drop_stale_pending_packages|step:drop_pending_packages"
    clear = "dango.ingestion.aborted_load.clear_marker|file:unlink"
    assert save in keys and drop in keys and clear in keys, keys
    assert keys.index(save) < keys.index(drop) < keys.index(clear), keys
