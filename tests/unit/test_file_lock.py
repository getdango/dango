"""tests/unit/test_file_lock.py

`exclusive_file_lock` keeps other processes and other threads out while it is held, lets the
holding thread take it again, and lets the block run unlocked rather than hang when it cannot be
had.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from dango.utils.file_lock import exclusive_file_lock

pytestmark = pytest.mark.unit

_HOLDER = """
import sys, time
from pathlib import Path
from dango.utils.file_lock import exclusive_file_lock
with exclusive_file_lock(Path(sys.argv[1])) as held:
    print("held" if held else "not-held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


def _hold_in_another_process(lock: Path, seconds: float) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(lock), str(seconds)],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "held"
    return process


class TestOtherProcesses:
    def test_a_lock_another_process_holds_makes_this_one_wait(self, tmp_path: Path) -> None:
        lock = tmp_path / "state" / "x.lock"
        holder = _hold_in_another_process(lock, 1.5)
        try:
            started = time.monotonic()
            with exclusive_file_lock(lock, wait_seconds=20) as held:
                waited = time.monotonic() - started
                assert held is True
        finally:
            holder.wait(timeout=30)

        assert waited >= 1.0

    def test_a_lock_that_is_not_let_go_in_time_lets_the_block_run_without_it(
        self, tmp_path: Path
    ) -> None:
        lock = tmp_path / "x.lock"
        holder = _hold_in_another_process(lock, 1.5)
        try:
            with exclusive_file_lock(lock, wait_seconds=0.2) as held:
                assert held is False
        finally:
            holder.wait(timeout=30)

    def test_the_lock_is_free_again_after_the_block(self, tmp_path: Path) -> None:
        lock = tmp_path / "x.lock"
        with exclusive_file_lock(lock) as held:
            assert held is True
        holder = _hold_in_another_process(lock, 0.1)  # would print not-held if still locked
        holder.wait(timeout=30)


class TestOtherThreads:
    def test_a_second_thread_waits_until_the_first_is_done(self, tmp_path: Path) -> None:
        lock = tmp_path / "x.lock"
        order: list[str] = []
        first_has_it = threading.Event()

        def second() -> None:
            first_has_it.wait(timeout=5)
            with exclusive_file_lock(lock, wait_seconds=10) as held:
                order.append(f"second:{held}")

        thread = threading.Thread(target=second)
        thread.start()
        with exclusive_file_lock(lock) as held:
            first_has_it.set()
            thread.join(timeout=0.5)
            assert thread.is_alive()  # still waiting
            order.append(f"first:{held}")
        thread.join(timeout=10)

        assert order == ["first:True", "second:True"]

    def test_the_holding_thread_may_take_it_again(self, tmp_path: Path) -> None:
        lock = tmp_path / "x.lock"
        with exclusive_file_lock(lock) as outer:
            with exclusive_file_lock(lock) as inner:
                assert (outer, inner) == (True, True)
