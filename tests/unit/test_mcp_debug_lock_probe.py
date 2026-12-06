"""tests/unit/test_mcp_debug_lock_probe.py

The MCP debug tool reports the dbt lock as held or free on Windows, where DbtLock locks with msvcrt.
"""

from __future__ import annotations

import errno
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from dango.cli.commands import mcp_debug
from dango.exceptions import DbtLockError
from dango.utils.dbt_lock import DbtLock


def _state_dir(root: Path) -> Path:
    state = root / ".dango" / "state"
    state.mkdir(parents=True)
    return state


@pytest.mark.unit
@pytest.mark.skipif(sys.platform != "win32", reason="msvcrt locks exist on Windows only")
class TestLockStatusWindows:
    def test_lock_held_by_dbt_lock_is_reported_held(self, tmp_path: Path) -> None:
        with DbtLock(tmp_path, source="cli", operation="run_transform"):
            held = mcp_debug._lock_status(tmp_path)
        assert held["held"] is True
        assert held["holder"]["operation"] == "run_transform"
        assert held["last_holder"] is None

    def test_free_lock_is_reported_free_with_last_holder(self, tmp_path: Path) -> None:
        with DbtLock(tmp_path, source="cli", operation="run_transform"):
            pass
        free = mcp_debug._lock_status(tmp_path)
        assert free["held"] is False
        assert free["holder"] is None
        assert free["last_holder"]["operation"] == "run_transform"

    def test_info_file_alone_is_not_held(self, tmp_path: Path) -> None:
        state = _state_dir(tmp_path)
        (state / "dbt.lock").write_text("")
        (state / "dbt.lock.json").write_text(json.dumps({"operation": "old"}))
        result = mcp_debug._lock_status(tmp_path)
        assert result["held"] is False
        assert result["last_holder"] == {"operation": "old"}

    def test_probe_never_creates_the_lock_file(self, tmp_path: Path) -> None:
        _state_dir(tmp_path)
        result = mcp_debug._lock_status(tmp_path)
        assert result["held"] is False
        assert not (tmp_path / ".dango" / "state" / "dbt.lock").exists()

    def test_probe_leaves_a_free_lock_free(self, tmp_path: Path) -> None:
        with DbtLock(tmp_path, source="cli", operation="first"):
            pass
        assert mcp_debug._lock_status(tmp_path)["held"] is False
        second = DbtLock(tmp_path, source="cli", operation="second")
        assert second.acquire(timeout=0) is True
        second.release()

    def test_probe_leaves_a_held_lock_held(self, tmp_path: Path) -> None:
        holder = DbtLock(tmp_path, source="cli", operation="holder")
        assert holder.acquire(timeout=0) is True
        try:
            assert mcp_debug._lock_status(tmp_path)["held"] is True
            with pytest.raises(DbtLockError):
                DbtLock(tmp_path, source="cli", operation="other").acquire(timeout=0)
        finally:
            holder.release()


class _FakeMsvcrt(types.ModuleType):
    """A stand-in for msvcrt that records calls and lets a test choose the outcome."""

    LK_UNLCK = 0
    LK_LOCK = 1
    LK_NBLCK = 2

    def __init__(self, lock_error: OSError | None = None, unlock_error: OSError | None = None):
        super().__init__("msvcrt")
        self.calls: list[int] = []
        self.lock_error = lock_error
        self.unlock_error = unlock_error

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        self.calls.append(mode)
        assert nbytes == 1
        if mode == self.LK_UNLCK and self.unlock_error is not None:
            raise self.unlock_error
        if mode != self.LK_UNLCK and self.lock_error is not None:
            raise self.lock_error
        if mode == self.LK_LOCK:
            raise AssertionError("a blocking lock would hang the debug tool")


@pytest.fixture
def windows_probe(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Run `_lock_status` down its Windows path with a fake msvcrt; returns a setter."""

    def install(fake: _FakeMsvcrt) -> _FakeMsvcrt:
        monkeypatch.setattr(mcp_debug.sys, "platform", "win32")
        monkeypatch.setitem(sys.modules, "msvcrt", fake)
        return fake

    return install


@pytest.mark.unit
class TestLockStatusWindowsPath:
    def _project(self, tmp_path: Path) -> Path:
        state = _state_dir(tmp_path)
        (state / "dbt.lock").write_text("")
        (state / "dbt.lock.json").write_text(json.dumps({"operation": "x"}))
        return tmp_path

    def test_free_lock_is_probed_without_blocking_and_released(
        self, tmp_path: Path, windows_probe: Any
    ) -> None:
        fake = windows_probe(_FakeMsvcrt())
        result = mcp_debug._lock_status(self._project(tmp_path))
        assert result["held"] is False
        assert result["holder"] is None
        assert result["last_holder"] == {"operation": "x"}
        assert fake.calls == [_FakeMsvcrt.LK_NBLCK, _FakeMsvcrt.LK_UNLCK]

    @pytest.mark.parametrize("code", [errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)])
    def test_locking_violation_means_held(
        self, tmp_path: Path, windows_probe: Any, code: int
    ) -> None:
        fake = windows_probe(_FakeMsvcrt(lock_error=OSError(code, "locked")))
        result = mcp_debug._lock_status(self._project(tmp_path))
        assert result["held"] is True
        assert result["holder"] == {"operation": "x"}
        assert result["last_holder"] is None
        assert fake.calls == [_FakeMsvcrt.LK_NBLCK]

    def test_unexpected_lock_error_means_unknown(self, tmp_path: Path, windows_probe: Any) -> None:
        windows_probe(_FakeMsvcrt(lock_error=OSError(errno.EINVAL, "bad")))
        result = mcp_debug._lock_status(self._project(tmp_path))
        assert result["held"] is None
        assert result["holder"] is None
        assert result["last_holder"] == {"operation": "x"}

    def test_failed_unlock_still_reports_free(self, tmp_path: Path, windows_probe: Any) -> None:
        windows_probe(_FakeMsvcrt(unlock_error=OSError(errno.EACCES, "not locked")))
        assert mcp_debug._lock_status(self._project(tmp_path))["held"] is False

    def test_lock_file_that_cannot_be_opened_means_unknown(
        self, tmp_path: Path, windows_probe: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        windows_probe(_FakeMsvcrt())
        project = self._project(tmp_path)
        real_open = open

        def refuse(file: Any, *args: Any, **kwargs: Any) -> Any:
            if Path(file).name == "dbt.lock":
                raise PermissionError(errno.EACCES, "denied")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr("builtins.open", refuse)
        assert mcp_debug._lock_status(project)["held"] is None

    def test_missing_lock_file_is_free_and_not_created(
        self, tmp_path: Path, windows_probe: Any
    ) -> None:
        fake = windows_probe(_FakeMsvcrt())
        _state_dir(tmp_path)
        result = mcp_debug._lock_status(tmp_path)
        assert result["held"] is False
        assert fake.calls == []
        assert not (tmp_path / ".dango" / "state" / "dbt.lock").exists()

    def test_probe_does_not_truncate_the_lock_file(
        self, tmp_path: Path, windows_probe: Any
    ) -> None:
        windows_probe(_FakeMsvcrt())
        project = self._project(tmp_path)
        lock = project / ".dango" / "state" / "dbt.lock"
        lock.write_bytes(b"keep")
        assert mcp_debug._lock_status(project)["held"] is False
        assert lock.read_bytes() == b"keep"
