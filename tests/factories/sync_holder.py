"""tests/factories/sync_holder.py

A second real process that is in the middle of syncing a source, and `run_sync` as the other caller.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import dango
from dango.config.models import DataSource, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync

# `run_sync` of one source in its own process; the load itself is replaced by a wait for "release".
_HOLDER = textwrap.dedent(
    """
    import os, sys, time
    from pathlib import Path
    from unittest.mock import MagicMock, patch

    from dango.config.models import DataSource, SourceType
    from dango.ingestion.dlt_runner import DltPipelineRunner, run_sync

    root, name = Path(sys.argv[1]), sys.argv[2]

    def run_source(self, config, *args, **kwargs):
        (root / ("loading_" + name)).write_text(str(os.getpid()), encoding="utf-8")
        while not (root / ("release_" + name)).exists():
            time.sleep(0.05)
        return {"status": "success", "source": name, "rows_loaded": 0}

    with (
        patch.object(DltPipelineRunner, "run_source", run_source),
        patch("dango.transformation.generator.DbtModelGenerator", MagicMock()),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        run_sync(root, [DataSource(name=name, type=SourceType.CHESS)], skip_dbt=True)
    """
)


def source(name: str) -> DataSource:
    return DataSource(name=name, type=SourceType.CHESS)


def wait_for(path: Path, process: subprocess.Popen[Any] | None = None, timeout: float = 90) -> None:
    deadline = time.time() + timeout
    while not path.exists():
        assert process is None or process.poll() is None, f"process ended before {path.name}"
        assert time.time() < deadline, f"timed out waiting for {path.name}"
        time.sleep(0.05)


class Holder:
    """The other process; `pid` is the interpreter's own (on Windows not the launcher's)."""

    def __init__(self, process: subprocess.Popen[Any], pid: int) -> None:
        self.process, self.pid = process, pid

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(10)


@contextlib.contextmanager
def syncing_elsewhere(root: Path, name: str) -> Iterator[Holder]:
    """Another process inside a sync of *name* for the length of the block (then it finishes)."""
    for marker in (f"loading_{name}", f"release_{name}"):
        (root / marker).unlink(missing_ok=True)
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(dango.__file__).resolve().parents[1]),
        "PYTHONIOENCODING": "utf-8",
    }
    process = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(root), name],
        env=env,
        stdout=subprocess.DEVNULL,
    )
    try:
        marker = root / f"loading_{name}"
        wait_for(marker, process)
        while not marker.read_text(encoding="utf-8"):
            time.sleep(0.05)
        yield Holder(process, int(marker.read_text(encoding="utf-8")))
        if process.poll() is None:
            (root / f"release_{name}").write_text("yes", encoding="utf-8")
            assert process.wait(60) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(10)


def run_here(
    root: Path, *names: str, load: Any = None, **kwargs: Any
) -> tuple[dict[str, Any], list[str]]:
    """`run_sync` of *names* in this process; returns the summary and the sources it loaded."""
    loaded: list[str] = []

    def run_source(self: DltPipelineRunner, config: DataSource, *args: Any, **kw: Any) -> Any:
        loaded.append(config.name)
        if load is not None:
            load(config.name)
        return {"status": "success", "source": config.name, "rows_loaded": 0}

    with (
        patch.object(DltPipelineRunner, "run_source", autospec=True, side_effect=run_source),
        patch("dango.transformation.generator.DbtModelGenerator", MagicMock()),
        patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
    ):
        summary = run_sync(root, [source(n) for n in names], skip_dbt=True, **kwargs)
    return summary, loaded
