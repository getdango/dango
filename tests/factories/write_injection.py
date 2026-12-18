"""tests/factories/write_injection.py

Adds file writes to the failure-injection harness: the first write into a file Dango opened for writing is a point.

The committed harness (``failure_injection.py``) watches warehouse statements, renames and deletes,
but not the writes themselves. This module also stops a run just before the first ``write()`` into
a file that Dango code opened for writing (``open``, ``Path.write_text``/``write_bytes``,
``os.fdopen``, ``tempfile``). Stopping there leaves what a kill or a full disk leaves: the file
exists, created or emptied by the open, with none of the new content. The key is
``<dango module>.<function>|file:write``.
"""

from __future__ import annotations

import builtins
import contextlib
import io
import os
import sys
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

from tests.factories import failure_injection as fi

# Modules between a Dango caller and io.open: the Dango frame above them is the site.
_WRAPPERS = (__name__, fi.__name__, "io", "_pyio", "os", "pathlib", "contextlib", "tempfile")


def _is_wrapper(module: str) -> bool:
    return any(module == name or module.startswith(name + ".") for name in _WRAPPERS)


def _dango_site() -> str | None:
    """``module.function`` of the Dango code that opened the file, or None for other code."""
    frame = sys._getframe(2)
    while frame is not None and _is_wrapper(frame.f_globals.get("__name__", "")):
        frame = frame.f_back
    if frame is None:
        return None
    module = frame.f_globals.get("__name__", "")
    return f"{module}.{frame.f_code.co_name}" if module.startswith("dango.") else None


class _FirstWrite:
    """A file object whose first write is a point."""

    def __init__(self, inner: Any, key: str, name: str) -> None:
        self._inner, self._key, self._name, self._reached = inner, key, name, False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def __enter__(self) -> _FirstWrite:
        self._inner.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._inner.__exit__(*exc)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._inner)

    def _reach(self) -> None:
        if not self._reached and fi._ACTIVE:
            self._reached = True
            detail = f"write {self._name}"
            fi._ACTIVE[-1].reach(self._key, "file", False, detail, fi.InjectedFailure)

    def write(self, data: Any) -> Any:
        self._reach()
        return self._inner.write(data)

    def writelines(self, lines: Any) -> Any:
        self._reach()
        return self._inner.writelines(lines)


def _watching(real: Callable[..., Any]) -> Callable[..., Any]:
    def opener(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real(file, mode, *args, **kwargs)
        if fi._ACTIVE and isinstance(mode, str) and set(mode) & set("wax+"):
            site = _dango_site()
            if site is not None:
                return _FirstWrite(handle, f"{site}|file:write", os.path.basename(str(file)))
        return handle

    return opener


@contextlib.contextmanager
def injecting(injector: fi.Injector) -> Iterator[fi.Injector]:
    """The harness's ``injecting`` plus a point at the first write into each file Dango opens."""
    real_open = io.open
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(builtins, "open", _watching(real_open)))
        stack.enter_context(patch.object(io, "open", _watching(real_open)))
        stack.enter_context(fi.injecting(injector))
        yield injector
