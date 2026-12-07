"""tests/unit/test_service_guard_holder.py

The restart guard does not wait for a restore's sync-lock holder: it only waits, and it lives as
long as a paused client's connection. A copy the holder waits for still keeps the guard waiting.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories.guard_script import command_lines, run_script
from tests.unit.test_service_guard import _busy_command_lines

pytestmark = pytest.mark.unit


def _short_cap(tmp_path: Path) -> str:
    """The guard script with a cap of 40 checks instead of 480 (same loop; keeps tests fast)."""
    from dango.platform.cloud.service_guard import MAX_POLLS, guard_script

    cap = f"[ $n -lt {MAX_POLLS} ]"
    script = guard_script(str(tmp_path / "fired"))
    assert script.count(cap) == 1
    return script.replace(cap, "[ $n -lt 40 ]")


def test_the_sync_lock_holder_alone_does_not_keep_the_site_down(tmp_path: Path) -> None:
    """A paused restore client keeps its holder alive; the holder only waits, so the site starts
    after the quiet minute, not at the cap."""
    from dango.platform.cloud.service_guard import QUIET_POLLS

    pgrep, systemctl = run_script(tmp_path, [], then="holder", script=_short_cap(tmp_path))
    assert len(pgrep) == QUIET_POLLS
    assert systemctl == ["systemctl start dango-web"]


def test_a_copy_running_beside_the_holder_still_counts_as_busy(tmp_path: Path) -> None:
    pgrep, systemctl = run_script(tmp_path, [], then="holder+busy", script=_short_cap(tmp_path))
    assert len(pgrep) == 40, "a running copy must keep the guard waiting, up to its cap"
    assert systemctl == ["systemctl start dango-web"]


def test_the_quiet_count_starts_once_the_copy_ends_and_only_the_holder_is_left(
    tmp_path: Path,
) -> None:
    from dango.platform.cloud.service_guard import QUIET_POLLS

    pgrep, systemctl = run_script(tmp_path, ["holder+busy"] * 3, then="holder")
    assert len(pgrep) == 3 + QUIET_POLLS
    assert systemctl == ["systemctl start dango-web"]


def test_every_holder_process_carries_the_text_the_guard_skips() -> None:
    """The guard skips a process whose command line holds DANGO-LOCKS: every holder process has
    it (from HOLDER_SCRIPT), no other Dango step does."""
    from dango.platform.cloud.restore_source_locks import HOLDER_SCRIPT

    assert "DANGO-LOCKS" in HOLDER_SCRIPT
    lines = command_lines()
    assert "DANGO-LOCKS" in " ".join(lines[202]) and "DANGO-LOCKS" in " ".join(lines[203])
    assert "DANGO-LOCKS" not in " ".join(lines[101])
    for line in _busy_command_lines():
        assert "DANGO-LOCKS" not in line, line
