"""tests/unit/test_zz_signal_lab.py

TEMPORARY Windows lab for the real-signal flake (M7). Not to be merged.
"""

from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import dango
from dango.ingestion.dlt_runner import DltPipelineRunner
from tests.factories.console_interrupt import _PRESS_CTRL_C, OWN_CONSOLE

_spec = importlib.util.spec_from_file_location(
    "_real_signal_for_lab", Path(__file__).with_name("test_file_source_real_signal.py")
)
assert _spec is not None and _spec.loader is not None
real = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(real)

LAB_N = int(os.environ.get("SIGNAL_LAB_N", "0"))
VARIANT = os.environ.get("SIGNAL_LAB_VARIANT", "baseline")

_DIAG_SETUP = """
import faulthandler, socket
_diag = open(root / "diag.txt", "a", buffering=1, encoding="utf-8")
def _log(msg):
    _diag.write("%.3f %s %s\\n" % (time.monotonic(), threading.current_thread().name, msg))
_stacks = open(root / "stacks.txt", "w", encoding="utf-8")
faulthandler.dump_traceback_later(12, repeat=True, file=_stacks)
_r, _w = socket.socketpair()
_w.setblocking(False)
signal.set_wakeup_fd(_w.fileno(), warn_on_full_buffer=False)
def _wake_reader():
    while True:
        data = _r.recv(64)
        _log("C-level signal trip (wakeup fd) %r" % list(data))
threading.Thread(target=_wake_reader, daemon=True, name="wake").start()
def _handler(signum, frame):
    _log("python SIGINT handler ran")
    raise KeyboardInterrupt
signal.signal(signal.SIGINT, _handler)
import atexit
atexit.register(lambda: _log("atexit"))
def _monitor():
    while True:
        time.sleep(3)
        _log("alive")
threading.Thread(target=_monitor, daemon=True, name="monitor").start()
from dango.ingestion import file_refresh as _fr, csv_loader as _cl
_orig_finish = _fr.finish_aborted_refresh
def _finish(*a, **k):
    _log("finish_aborted_refresh enter %r" % (type(a[0]).__name__,))
    try:
        return _orig_finish(*a, **k)
    finally:
        _log("finish_aborted_refresh exit")
_fr.finish_aborted_refresh = _finish
_orig_load = _cl.CSVLoader.load
def _load(self, *a, **k):
    _log("load enter")
    try:
        return _orig_load(self, *a, **k)
    except BaseException as e:
        _log("load raised %s" % type(e).__name__)
        raise
    finally:
        _log("load exit")
_cl.CSVLoader.load = _load
_log("child ready")
"""

_SLOW_START = """        try:
            conn.execute("""
_SLOW_START_LOG = """        _log("slow query start")
        try:
            conn.execute("""
_SLOW_END = """        finally:
            done.set()"""
_SLOW_END_LOG = """        except BaseException as _e:
            _log("slow query raised %s: %s" % (type(_e).__name__, _e))
            raise
        finally:
            done.set()"""
_MARKER = """                    marker.write_text("in-load", encoding="utf-8")"""
_MARKER_LOG = """                    marker.write_text("in-load", encoding="utf-8")
                    _log("marker written progress=%r" % conn.query_progress())"""


def _child() -> str:
    child = real.CHILD
    for old, new in [
        ("signal.signal(signal.SIGINT, signal.default_int_handler)\n", _DIAG_SETUP),
        (_SLOW_START, _SLOW_START_LOG),
        (_SLOW_END, _SLOW_END_LOG),
        (_MARKER, _MARKER_LOG),
    ]:
        assert child.count(old) == 1, old
        child = child.replace(old, new)
    return child


def _press(proc: subprocess.Popen, log) -> None:
    started = time.monotonic()
    if sys.platform != "win32":
        proc.send_signal(signal.SIGINT)
        log("press (POSIX SIGINT)")
        return
    done = subprocess.run(
        [sys.executable, "-c", _PRESS_CTRL_C, str(proc.pid)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    log(
        f"press rc={done.returncode} took={time.monotonic() - started:.2f}s "
        f"out={done.stdout.strip()!r} err={done.stderr.strip()[-300:]!r}"
    )


def _run(root: Path) -> tuple[int | None, str, str]:
    marker = root / "marker.txt"
    script = root / "child_script.py"
    script.write_text(_child(), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(dango.__file__).resolve().parents[1]),
        "DO_NOT_TRACK": "1",
        "DANGO_TELEMETRY": "false",
        "RUNTIME__DLTHUB_TELEMETRY": "false",
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        "PYTHONUTF8": "1",
    }
    parent_log: list[str] = []

    def log(msg: str) -> None:
        parent_log.append(f"{time.monotonic():.3f} parent {msg}")

    proc = subprocess.Popen(
        [sys.executable, str(script), str(root), str(marker), "csv", "1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        env=env,
        creationflags=OWN_CONSOLE,
    )
    log(f"child started pid={proc.pid}")
    lines: list[str] = []
    interrupted_seen = threading.Event()

    def read_output() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            if "Sync interrupted" in line:
                interrupted_seen.set()

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    code: int | None = None
    try:
        deadline = time.monotonic() + 90
        while not marker.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        log(f"marker={marker.exists()} poll={proc.poll()}")
        if marker.exists():
            for _ in range(4):
                _press(proc, log)
                if interrupted_seen.wait(timeout=10) or proc.poll() is not None:
                    break
            try:
                code = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                log("child did not exit after the signal")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        reader.join(timeout=10)
    log(f"exit code={code}")
    diag = ""
    for name in ("diag.txt", "stacks.txt"):
        path = root / name
        if path.exists():
            diag += (
                f"\n--- {name} ---\n" + path.read_text(encoding="utf-8", errors="replace")[-6000:]
            )
    return code, "".join(lines), "\n".join(parent_log) + diag


@pytest.mark.skipif(LAB_N == 0, reason="lab only (SIGNAL_LAB_N)")
@pytest.mark.parametrize("i", range(max(LAB_N, 1)))
def test_signal_lab(i, tmp_path):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    (uploads / "a.csv").write_text("id,item\n1,a\n2,b\n", encoding="utf-8")
    (uploads / "b.csv").write_text("id,item\n3,c\n", encoding="utf-8")
    runner = DltPipelineRunner(tmp_path)
    assert runner._run_csv_source(real._source("csv", tmp_path))["status"] == "success"
    (uploads / "big.csv").write_text("id,item\n4,d\n", encoding="utf-8")
    code, out, diag = _run(tmp_path)
    report = f"VARIANT={VARIANT} code={code}\n--- output ---\n{out[-3000:]}\n--- diag ---\n{diag}"
    print(report)
    assert code == 0 and "RESULT:" in out and "interrupted" in out, report
    _ = signal  # keep import


class _DumpingPopen(subprocess.Popen):
    """Popen whose kill() first records the child's Python and native stacks (py-spy)."""

    def kill(self) -> None:
        if self.poll() is None:
            dump = subprocess.run(
                ["py-spy", "dump", "--native", "--locals", "--pid", str(self.pid)],
                capture_output=True,
                text=True,
                timeout=120,
            )
            print(f"PY-SPY DUMP rc={dump.returncode}\n{dump.stdout}\n{dump.stderr}")
            _STATE["dumped"] = dump.stdout + dump.stderr
        super().kill()


_STATE: dict[str, str] = {}


@pytest.mark.skipif(LAB_N == 0, reason="lab only (SIGNAL_LAB_N)")
@pytest.mark.parametrize("i", range(max(LAB_N, 1)))
def test_real_test_repeated(i, tmp_path, monkeypatch):
    """The real test, unchanged child and helper; stacks dumped before a kill."""
    presses: list[str] = []
    original_press = real.press_ctrl_c

    def press(proc):
        started = time.monotonic()
        original_press(proc)
        presses.append(f"{started:.3f} press took {time.monotonic() - started:.2f}s")

    monkeypatch.setattr(real, "press_ctrl_c", press)
    monkeypatch.setattr(real.subprocess, "Popen", _DumpingPopen)
    _STATE.clear()
    try:
        real.test_real_signal_in_a_file_load_is_an_interrupt_and_keeps_the_previous_data(
            "csv", signal.SIGINT, True, tmp_path
        )
    except BaseException as exc:
        raise AssertionError(
            f"{exc}\nPRESSES at {presses} (now {time.monotonic():.3f})\n"
            f"DUMP:\n{_STATE.get('dumped', '(none)')}"
        ) from None


@pytest.mark.skipif(LAB_N == 0, reason="lab only (SIGNAL_LAB_N)")
def test_pyspy_dump_works():
    """Positive control: the stack dump used above can read a live child on this runner."""
    proc = _DumpingPopen([sys.executable, "-c", "import time\ntime.sleep(60)"])
    time.sleep(3)
    _STATE.clear()
    proc.kill()
    proc.wait()
    assert "sleep" in _STATE.get("dumped", ""), _STATE
