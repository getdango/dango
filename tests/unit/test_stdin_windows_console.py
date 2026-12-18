"""tests/unit/test_stdin_windows_console.py

On Windows the NUL device (`stdin=DEVNULL`, `< NUL`) says it is a terminal; `stdin_is_interactive`
asks Windows whether stdin is a console instead, so `dango sync --full-refresh` fails fast there.
"""

from __future__ import annotations

import ctypes
import sys
import types
from typing import Any

import pytest

from dango.cli import utils as cli_utils

pytestmark = pytest.mark.unit


class _Tty:
    closed = False

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 7


def _windows(monkeypatch: pytest.MonkeyPatch, *, console: bool) -> list[Any]:
    """Emulate Windows: msvcrt.get_osfhandle and kernel32.GetConsoleMode (0 for the NUL device)."""
    asked: list[Any] = []

    def get_console_mode(handle: Any, _mode: Any) -> int:
        asked.append(handle)
        return 1 if console else 0

    monkeypatch.setitem(
        sys.modules, "msvcrt", types.SimpleNamespace(get_osfhandle=lambda fd: ("handle", fd))
    )
    kernel32 = types.SimpleNamespace(GetConsoleMode=get_console_mode)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=kernel32), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    return asked


@pytest.mark.parametrize("console", [True, False])
def test_windows_asks_whether_stdin_is_a_console(
    monkeypatch: pytest.MonkeyPatch, console: bool
) -> None:
    monkeypatch.setattr(sys, "stdin", _Tty())
    asked = _windows(monkeypatch, console=console)
    assert cli_utils.stdin_is_interactive() is console
    assert asked == [("handle", 7)]


def test_windows_a_stream_without_a_descriptor_is_taken_at_its_word(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoFileno(_Tty):
        def fileno(self) -> int:
            raise OSError("no descriptor")

    monkeypatch.setattr(sys, "stdin", NoFileno())
    asked = _windows(monkeypatch, console=False)
    assert cli_utils.stdin_is_interactive() is True
    assert asked == []


def test_windows_is_not_asked_when_stdin_is_no_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    class Pipe(_Tty):
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(sys, "stdin", Pipe())
    asked = _windows(monkeypatch, console=True)
    assert cli_utils.stdin_is_interactive() is False
    assert asked == []


def test_other_platforms_do_not_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setitem(sys.modules, "msvcrt", None)  # importing it would fail
    assert cli_utils.stdin_is_interactive() is True


def test_windows_a_descriptor_without_a_handle_is_not_a_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdin", _Tty())
    asked = _windows(monkeypatch, console=True)

    def no_handle(_fd: int) -> int:
        raise OSError(9, "Bad file descriptor")

    monkeypatch.setitem(sys.modules, "msvcrt", types.SimpleNamespace(get_osfhandle=no_handle))
    assert cli_utils.stdin_is_interactive() is False
    assert asked == []
