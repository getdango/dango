"""tests/conftest.py

Root test fixtures for the Dango test suite.
"""

import logging
import os
from pathlib import Path

import keyring
import keyring.backend
import keyring.errors
import pytest
import structlog
import yaml

from tests import local_limits, windows_exclusions
from tests.factories.config_factories import (
    make_dango_config,
    make_project_context,
    make_sources_config,
)

# pytest-xdist workers inherit the COLUMNS/LINES that readline sets in the controller's C
# environment. A Rich console built with them keeps that width for good, so tests could no longer
# widen it. Must run before anything imports ``dango.cli``.
if os.environ.get("PYTEST_XDIST_WORKER"):
    os.environ.pop("COLUMNS", None)
    os.environ.pop("LINES", None)

_session_id = f"{Path.cwd().name}:{os.getpid()}"


def _blocked_webbrowser_open(url, *args, **kwargs):
    raise AssertionError(
        f"webbrowser.open({url!r}) called without being mocked. Tests must never open a "
        "real browser — patch webbrowser.open (or the module-level `webbrowser` import, "
        "for source modules that import it at module scope) explicitly in the test."
    )


@pytest.fixture(autouse=True)
def _restore_environ():
    """Undo ``os.environ`` changes left by a test or by the code it ran.

    Product code sets ``DIGITALOCEAN_TOKEN``, ``DANGO_PROJECT_ROOT`` and others directly. Without
    this, a test's result can depend on which tests ran earlier in the same process.
    """
    saved = dict(os.environ)
    yield
    for name in set(os.environ) - set(saved):
        del os.environ[name]
    os.environ.update(saved)


@pytest.fixture(autouse=True)
def _restore_logging():
    """Undo logging set up by a test or by the code it ran (any `dango` command does).

    structlog and the root logger are process-wide, so without this a test's captured output
    depends on which test files ran earlier in the same worker.
    """
    from dango.logging import _DangoFileHandler

    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    config = structlog.get_config() if structlog.is_configured() else None
    yield
    # Only the handlers configure_logging() adds; pytest manages its own (subclasses).
    for handler in root.handlers[:]:
        ours = type(handler) is logging.StreamHandler or isinstance(handler, _DangoFileHandler)
        if ours and handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)
    if config is None:
        structlog.reset_defaults()
    else:
        structlog.configure(**config)


@pytest.fixture
def cli_logging(_restore_logging, capsys: pytest.CaptureFixture[str]) -> None:
    """Log the way `dango` does, to the captured stderr: debug records stay off the console.

    For tests that assert on console output of code that also logs. ``_restore_logging`` puts
    the process back to unconfigured structlog, which prints every record to stdout.
    """
    from dango.logging import configure_logging

    configure_logging(file_logging=False)


@pytest.fixture(autouse=True)
def _block_real_webbrowser_open(_restore_environ, monkeypatch):
    """Fail loudly if any test path reaches a real, unmocked webbrowser.open() call.

    A test in this suite once called a function with url="https://example.com" without
    realizing that function unconditionally opens a real browser — every run of that test
    opened a real tab, on every machine, for weeks, undetected by grep because the call site
    and the URL string live in different files. This fixture turns any future instance of
    that bug class into an immediate, loud test failure instead of a silent side effect.

    ``_restore_environ`` is requested first so it is set up before ``monkeypatch`` and torn down
    after it: ``monkeypatch`` undo can otherwise put a leaked value back.
    """
    monkeypatch.setattr("webbrowser.open", _blocked_webbrowser_open)


class _InMemoryKeyring(keyring.backend.KeyringBackend):
    """Process-local keyring so tests never reach the OS keychain."""

    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        try:
            del self._store[(service, username)]
        except KeyError:
            raise keyring.errors.PasswordDeleteError(username) from None


@pytest.fixture(autouse=True)
def _isolate_keyring():
    """Every test gets a fresh in-memory keyring; the real keychain is never read or written."""
    backend = _InMemoryKeyring()
    previous = keyring.get_keyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


@pytest.fixture(autouse=True, scope="session")
def _keyring_backend_for_subprocesses():
    """Child processes (e.g. `dango init` in integration tests) inherit a backend that never touches the OS keychain."""
    mp = pytest.MonkeyPatch()
    mp.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """`Path.home()` (used by `dango/platform/cloud/ssh.py`, `~/.dango/...`) points at a throwaway dir."""
    home = str(tmp_path_factory.mktemp("home"))
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)  # what `Path.home()` and `~` read on Windows
    monkeypatch.delenv("DIGITALOCEAN_TOKEN", raising=False)  # no test may reach the DO API
    # dlt prefers both over HOME: a test that removes a pipeline dir must never reach real state.
    # A test that needs one sets it itself, inside the test.
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


@pytest.fixture
def machine_wide_dlt_state(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep dlt state in one folder under the test's HOME (``DLT_DATA_DIR``), as 1.0.14 did locally.

    For tests of runner behaviour that does not depend on where the state lives and that read it
    with ``dlt.attach(name)``. Each project's own ``.dlt/pipelines`` (the default) is covered by
    ``test_per_project_sync_state.py`` and the failure-injection suites. Request it after any fixture
    that changes HOME.
    """
    data_dir = Path(os.environ["HOME"]) / ".dlt"
    monkeypatch.setenv("DLT_DATA_DIR", str(data_dir))
    return data_dir


@pytest.fixture
def fresh_dlt_runtime(monkeypatch: pytest.MonkeyPatch):
    """Give a test the dlt runtime of a fresh process: no run context, telemetry not started.

    dlt initialises its runtime (and starts telemetry) once per process, when the run context
    is first created, so a test that asserts the runtime starts during a sync only sees that
    when no earlier test in the same process has already created the context.

    Both are reset again afterwards: the context keeps the settings of the project it was
    pointed at (its ``.dlt/config.toml`` and secrets), which later tests must not inherit.
    """
    from dlt.common.configuration.container import Container
    from dlt.common.configuration.specs.pluggable_run_context import PluggableRunContext
    from dlt.common.runtime import anon_tracker, telemetry

    def _reset() -> None:
        telemetry.stop_telemetry()
        container = Container()
        if PluggableRunContext in container:
            del container[PluggableRunContext]

    _reset()
    monkeypatch.setattr(anon_tracker, "_ANON_TRACKER_ENDPOINT", None)
    yield
    _reset()


@pytest.fixture
def rsync_available(monkeypatch):
    """Let ``deploy`` / ``remote push`` code run on Windows in tests that are not about the refusal.

    ``require_push_supported()`` refuses on native Windows (no rsync). Tests of flag checks, the
    wizard or MCP guards exercise code that runs on Windows up to that point, so they get the
    check answered as on Linux. Tests of the refusal itself (test_windows_deploy_refusal.py) do
    not use this fixture.
    """
    from dango.platform.cloud import rsync_transport

    monkeypatch.setattr(rsync_transport, "native_windows", lambda: False)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """On Windows, do not import the files listed as unable to load there."""
    if not windows_exclusions.active() or not collection_path.is_relative_to(config.rootpath):
        return None
    relative = collection_path.relative_to(config.rootpath).as_posix()
    return True if relative in windows_exclusions.whole_files() else None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """On Windows, deselect the tests listed in ``tests/windows_exclusions.yml``."""
    if not windows_exclusions.active():
        return
    ids = windows_exclusions.excluded_ids()
    dropped = [i for i in items if windows_exclusions.is_excluded(i.nodeid, ids)]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = [i for i in items if i not in set(dropped)]


@pytest.hookimpl(tryfirst=True)  # before xdist's own hook
def pytest_cmdline_main(config: pytest.Config) -> None:
    local_limits.cap_workers(config)


@pytest.hookimpl(trylast=True)  # after pytest's tmpdir plugin has made its factory
def pytest_configure(config: pytest.Config) -> None:
    local_limits.register(config)


def pytest_sessionstart(session):
    logger = logging.getLogger("pytest.session")
    logger.info("=" * 60)
    logger.info(f"SESSION START [{_session_id}]")


def pytest_sessionfinish(session, exitstatus):
    logger = logging.getLogger("pytest.session")
    logger.info(f"SESSION END [{_session_id}] exit={exitstatus}")


def pytest_runtest_logstart(nodeid, location):
    logging.getLogger("pytest.test").info(f"[{_session_id}] START {nodeid}")


def pytest_runtest_logfinish(nodeid, location):
    logging.getLogger("pytest.test").info(f"[{_session_id}] END {nodeid}")


@pytest.fixture
def sample_project_context():
    """A minimal valid ProjectContext instance (no I/O)."""
    return make_project_context()


@pytest.fixture
def sample_sources_config():
    """A SourcesConfig with one CSV source (no I/O)."""
    return make_sources_config()


@pytest.fixture
def sample_config(sample_project_context, sample_sources_config):
    """A complete DangoConfig combining project context and sources (no I/O)."""
    return make_dango_config(
        project=sample_project_context,
        sources=sample_sources_config,
    )


@pytest.fixture
def tmp_project_dir(tmp_path):
    """Create a temporary Dango project directory with valid config files.

    Returns the project root path containing .dango/project.yml and .dango/sources.yml.
    """
    dango_dir = tmp_path / ".dango"
    dango_dir.mkdir()

    project_data = {
        "project": {
            "name": "Test Project",
            "created_by": "test@example.com",
            "purpose": "Integration testing",
        }
    }
    with open(dango_dir / "project.yml", "w") as f:
        yaml.safe_dump(project_data, f, default_flow_style=False)

    sources_data = {
        "version": "1.0",
        "sources": [
            {
                "name": "test_csv",
                "type": "csv",
                "csv": {
                    "directory": str(tmp_path / "data"),
                },
            }
        ],
    }
    with open(dango_dir / "sources.yml", "w") as f:
        yaml.safe_dump(sources_data, f, default_flow_style=False)

    return tmp_path
