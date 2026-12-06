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


def _is_command(child: psutil.Process, command: list[str]) -> bool:
    """True when *child* is the dbt run started with *command*, not another child of this process.

    dbt is a console script, so the process may show the interpreter and the script before the
    arguments (and the interpreter's own path can differ from the one that was started). What
    identifies the run is the tail: the command's arguments (subcommand, project and profiles
    folders), exactly, after at least the program.
    """
    try:
        line = [os.path.normcase(part) for part in child.cmdline()]
    except psutil.Error:
        return False
    arguments = [os.path.normcase(part) for part in command[1:]]
    split = len(line) - len(arguments)
    return split >= 1 and line[split:] == arguments


def _rewrite_info(info_path: Path, child: psutil.Process | None) -> bool:
    """Set (or, for None, remove) the noted child in the holder info when this process holds the
    lock. True when done or when there is nothing to do, False when it should be tried again."""
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or info.get("pid") != os.getpid():
            return True  # not the lock holder: nothing to note, stop looking
        if child is None:
            if "dbt_child" not in info:
                return True
            del info["dbt_child"]
        else:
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


def _watch(info_path: Path, command: list[str], stop: threading.Event) -> None:
    while not stop.wait(_POLL_SECONDS):
        try:
            children = psutil.Process().children()
        except psutil.Error:
            continue
        for child in children:
            if _is_command(child, command) and _rewrite_info(info_path, child):
                return


@contextmanager
def record_dbt_child(project_root: Path, command: list[str]) -> Iterator[None]:
    """For the block, note the process started with *command* (the dbt run) in the lock holder info.

    Only a child whose command line is exactly *command* is noted: this process may start other
    children (a sync, for example) at the same time. The note is removed again when the block
    ends. Never raises and never delays the block more than a moment on exit.
    """
    stop = threading.Event()
    thread: threading.Thread | None = None
    command = [str(part) for part in command]
    info_path = lock_info_path(project_root)
    try:
        thread = threading.Thread(
            target=_watch,
            args=(info_path, command, stop),
            name="dbt-child-recorder",
            daemon=True,
        )
        thread.start()
    except RuntimeError:
        logger.debug("dbt_child_not_recorded", exc_info=True)
    try:
        yield
    finally:
        stop.set()
        if thread is not None:
            thread.join(timeout=1)
            _rewrite_info(info_path, None)  # the dbt run is over: nothing is left behind
