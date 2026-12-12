"""tests/unit/config_race_helpers.py

Shared by the config-write race tests: a second writer that acts while the first one is between
its read and its save.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from dango.ingestion.sources.setup_service import append_source

# how long a test lets the second writer run while the first one is between its read and its save
GIVE_THE_OTHER_WRITER = 0.7


def add_local_source(root: Path, name: str) -> None:
    """Append a local_files source to sources.yml (locks and re-reads by itself)."""
    append_source(
        root, {"name": name, "type": "local_files", "local_files": {"directory": f"data/{name}"}}
    )


class SecondWriter:
    """Runs a change from another thread, the way a parallel tool call would."""

    def __init__(
        self,
        root: Path | None = None,
        name: str = "late",
        *,
        action: Callable[[], None] | None = None,
        wait: float = GIVE_THE_OTHER_WRITER,
    ) -> None:
        """*wait*: how long ``start_and_wait_a_moment`` gives it. A test where the writer is
        expected to finish (nothing it needs is held) can wait longer, so a slow machine does not
        decide the outcome; a test where it is expected to be blocked keeps the short default."""

        def add_a_source() -> None:
            assert root is not None
            add_local_source(root, name)

        self._thread = threading.Thread(target=action or add_a_source)
        self._started = False
        self._wait = wait

    def start_and_wait_a_moment(self) -> bool:
        """Start once; True if it finished while the caller still holds what it holds."""
        if not self._started:
            self._started = True
            self._thread.start()
            self._thread.join(timeout=self._wait)
        return not self._thread.is_alive()

    def finish(self) -> None:
        """Wait for the second writer to be done."""
        if self._started:
            self._thread.join(timeout=30)
