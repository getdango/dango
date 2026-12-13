"""tests/local_limits.py

Limits on test runs on a developer machine, so that several runs at once cannot overload it.
``tests/conftest.py`` calls ``cap_workers`` and ``register``. When the ``CI`` environment
variable is set, both return at once and pytest behaves as if this module did not exist.

1. pytest-xdist runs at most ``MAX_WORKERS`` workers (``-n N`` and ``-n auto``).
2. More than ``FULL_RUN_TESTS`` tests are refused unless ``DANGO_FULL_TESTS=1``.
3. More than ``LARGE_RUN_TESTS`` tests need a machine-wide lock; a second such run is refused.
4. ``tmp_path`` directories are kept only for failed tests, and only for the last run.
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

MAX_WORKERS = 3
LARGE_RUN_TESTS = 500
FULL_RUN_TESTS = 3000

# Not under HOME: runs with a throwaway HOME must still see each other's lock. TMPDIR is not
# used on POSIX for the same reason.
_LOCK_DIR = Path(tempfile.gettempdir() if sys.platform == "win32" else "/tmp")
_LOCK_NAME = "dango-pytest-large-run.lock"
# Windows locks are mandatory: lock a byte far past the text, so a second run can read it.
_WINDOWS_LOCK_OFFSET = 1 << 30


def lock_path() -> Path:
    """The machine-wide lock file. ``DANGO_TEST_LOCK_FILE`` is for the tests of this module."""
    return Path(os.environ.get("DANGO_TEST_LOCK_FILE") or _LOCK_DIR / _LOCK_NAME)


def _open(path: Path) -> int:
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except PermissionError:
        # Linux refuses O_CREAT on another user's file in a sticky directory such as /tmp.
        return os.open(path, os.O_RDWR)
    try:
        os.chmod(path, 0o666)  # the umask must not keep other users of the machine out
    except OSError:
        pass
    return fd


def try_lock(path: Path) -> tuple[int | None, str]:
    """``(fd, "")`` when the lock is now held, ``(None, holder)`` when another process has it.

    The operating system drops the lock when the holding process ends, however it ends. On POSIX
    it is a record lock (``lockf``), which a forked child does not inherit, so a process left
    over from a killed run cannot keep it.
    """
    fd = _open(path)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        os.lseek(fd, 0, os.SEEK_SET)
        holder = os.read(fd, 1000).decode("utf-8", errors="replace")
        os.close(fd)
        return None, holder or "unknown process"
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, f"pid {os.getpid()} in {Path.cwd()}".encode())
    return fd, ""


def cap_workers(config: pytest.Config) -> None:
    """Rule 1. Call from a ``tryfirst`` ``pytest_cmdline_main``: it runs before
    ``pytest_configure``, and before xdist turns the worker count into processes."""
    if "CI" in os.environ:
        return
    requested = getattr(config.option, "numprocesses", None)
    if not requested or config.option.usepdb:  # with --pdb xdist handles it (no workers)
        return
    workers = requested
    if requested in ("auto", "logical"):
        workers = config.hook.pytest_xdist_auto_num_workers(config=config)
    if workers > MAX_WORKERS:
        print(
            f"Local test limit: -n {requested} capped at {MAX_WORKERS} workers.",
            file=sys.stderr,
            flush=True,
        )
    config.option.numprocesses = min(workers, MAX_WORKERS)


class _Limits:
    def __init__(self, config: pytest.Config) -> None:
        self.config = config
        self.checked = False
        self.lock_fd: int | None = None

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        # Under xdist the controller collects nothing and a worker is not the whole run.
        if not hasattr(session.config, "workerinput") and session.items:
            self._check(len(session.items))

    @pytest.hookimpl(optionalhook=True)  # unknown hook when xdist is not loaded
    def pytest_xdist_node_collection_finished(self, ids: list[str]) -> None:
        self._check(len(ids))  # runs on the controller, before any test is scheduled

    def _check(self, tests: int) -> None:
        if self.checked or self.config.option.collectonly:
            return
        self.checked = True
        if tests > FULL_RUN_TESTS and os.environ.get("DANGO_FULL_TESTS") != "1":
            pytest.exit(
                f"Local test limit: {tests} tests selected, more than {FULL_RUN_TESTS}. Run the "
                "related test files instead, or run the suite in CI "
                "(gh workflow run CI --ref <branch>, a workflow_dispatch run). To run it here "
                "anyway, set DANGO_FULL_TESTS=1.",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )
        if tests > LARGE_RUN_TESTS:
            self._lock(tests)

    def _lock(self, tests: int) -> None:
        try:
            self.lock_fd, holder = try_lock(lock_path())
        except OSError as exc:
            print(f"Local test limit: cannot use {lock_path()} ({exc}).", file=sys.stderr)
            return
        if self.lock_fd is None:
            pytest.exit(
                f"Local test limit: {tests} tests selected, and another run of more than "
                f"{LARGE_RUN_TESTS} tests is running on this machine ({holder}). Wait for it "
                "to finish, run fewer test files, or use CI.",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )

    def pytest_unconfigure(self) -> None:
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


def register(config: pytest.Config) -> None:
    """Rules 2 to 4; does nothing in CI. Call from ``pytest_configure``."""
    if "CI" in os.environ:
        return
    config.pluginmanager.register(_Limits(config), "dango-local-limits")
    # Rule 4. The ini options would apply in CI too, and pytest has no public way to set them
    # from here; tests/unit/test_local_test_limits.py fails if these attributes change.
    factory = getattr(config, "_tmp_path_factory", None)
    if factory is not None:
        factory._retention_policy = "failed"
        factory._retention_count = 1
