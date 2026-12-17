"""tests/factories/swap_kill_child.py

Child process for the V4-1 tests: one staged ``--full-refresh`` of the ``ev`` events source (ids
1..5, append, incremental) that ends itself hard (no cleanup runs, as with SIGKILL or Windows'
TerminateProcess) at one step between the swap and the saved position.

usage: python -m tests.factories.swap_kill_child <project> <method> <point>
<point>: ``commit`` (right after the swap committed: at ``_adopt_staged_cursor``), ``save`` (dlt's
save of the real pipeline's ``state.json`` with the new position), ``drop`` (position saved, before
the waiting packages are dropped) or ``clear`` (just before the stop on plain syncs is removed).
It exits ``KILL_EXIT_CODE`` at the point, 3 if the refresh ended without reaching it.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from dlt.pipeline.pipeline import Pipeline

import dango.ingestion.aborted_load as aborted_load
import dango.ingestion.dlt_runner as dr
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.empty_guard_runs import sync
from tests.factories.failure_injection import hard_kill
from tests.factories.refresh_cursor_runs import events


def _kill(*_args: Any, **_kwargs: Any) -> None:
    hard_kill()


def _kill_at_state_save() -> None:
    real_adopt = dr.adopt_staged_state

    def adopt(pipeline: Any, staged: Any) -> None:
        Pipeline._save_state = _kill  # type: ignore[method-assign,assignment]
        real_adopt(pipeline, staged)

    dr.adopt_staged_state = adopt


def main(argv: list[str]) -> int:
    project, method, point = Path(argv[0]), argv[1], argv[2]
    if point == "commit":
        DltPipelineRunner._adopt_staged_cursor = _kill  # type: ignore[method-assign,assignment]
    elif point == "save":
        _kill_at_state_save()
    elif point == "drop":
        DltPipelineRunner._drop_stale_pending_packages = _kill  # type: ignore[method-assign,assignment]
    elif point == "clear":
        aborted_load.clear_marker = _kill  # type: ignore[assignment]
    else:
        raise SystemExit(f"unknown point {point}")
    sync(DltPipelineRunner(project), method, "ev", events(5), full_refresh=True)
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
