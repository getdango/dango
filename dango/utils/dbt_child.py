"""dango/utils/dbt_child.py

Note in the dbt lock's holder info the dbt process the lock holder starts.

Level 0 module. If the holder is killed outright (SIGKILL, Windows End task, an out-of-memory
kill), dbt keeps running without a parent and without the lock. The next process that wants the
lock reads the noted process from the holder info and waits for it (see ``DbtLock.acquire``).
The process is identified by its id and its start time, so a reused id is never mistaken for it.
Local code: runs on Windows, macOS and Linux.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psutil

from dango.logging import get_logger

logger = get_logger(__name__)

_POLL_SECONDS = 0.05


def lock_info_path(project_root: Path) -> Path:
    """Where the dbt lock keeps its holder information."""
    return Path(project_root) / ".dango" / "state" / "dbt.lock.json"


def _note_child(info_path: Path, child: psutil.Process) -> bool:
    """Add *child* to the holder info when this process is the holder. True once noted."""
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or info.get("pid") != os.getpid():
            return True  # not the lock holder: nothing to note, stop looking
        info["dbt_child"] = {"pid": child.pid, "create_time": child.create_time()}
        temporary = info_path.with_name(f".{info_path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(info, indent=2), encoding="utf-8", newline="\n")
            os.replace(temporary, info_path)
        finally:
            temporary.unlink(missing_ok=True)
        return True
    except (OSError, ValueError, psutil.Error):
        return False


def _watch(info_path: Path, before: set[int], stop: threading.Event) -> None:
    while not stop.wait(_POLL_SECONDS):
        try:
            children = psutil.Process().children()
        except psutil.Error:
            continue
        for child in children:
            if child.pid not in before and _note_child(info_path, child):
                return


@contextmanager
def record_dbt_child(project_root: Path) -> Iterator[None]:
    """For the block, note the first process this one starts in the dbt lock holder info.

    Never raises and never delays the block more than a moment on exit.
    """
    stop = threading.Event()
    thread: threading.Thread | None = None
    try:
        before = {child.pid for child in psutil.Process().children()}
        thread = threading.Thread(
            target=_watch,
            args=(lock_info_path(project_root), before, stop),
            name="dbt-child-recorder",
            daemon=True,
        )
        thread.start()
    except (psutil.Error, RuntimeError):
        logger.debug("dbt_child_not_recorded", exc_info=True)
    try:
        yield
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=1)
