"""tests/unit/test_service_guard_matrix.py

A client that dies during a server backup, restore or push never leaves the site down for good.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from dango.platform.cloud.backup import create_backup, restore_from_archive, rollback
from dango.platform.cloud.deployer import push_deploy
from tests.factories.interruption_fakes import (
    BACKUP_DIR,
    SERVICE_GUARD_PREFIX,
    ConnectionLost,
    EventRecorder,
    FakeServer,
    Killed,
    distinct_backup_names,
)
from tests.unit.test_interruption_matrix_create_backup import EVENTS as BACKUP_EVENTS
from tests.unit.test_interruption_matrix_push_deploy import EVENTS as PUSH_EVENTS
from tests.unit.test_interruption_matrix_push_deploy import _fake_sync
from tests.unit.test_interruption_matrix_restore import EVENTS as RESTORE_EVENTS

pytestmark = pytest.mark.unit

ARCHIVE = f"{BACKUP_DIR}/backup-20260101-000000.tar.gz"


@pytest.fixture(autouse=True)
def _edges() -> Iterator[None]:
    with (
        distinct_backup_names(),
        patch("dango.platform.cloud.file_sync.sync_project_files", side_effect=_fake_sync),
        patch("dango.platform.cloud.runtime_ownership.venv_trust_findings", return_value=[]),
    ):
        yield


def _server() -> FakeServer:
    server = FakeServer()
    server.archives[ARCHIVE] = "complete"
    server._order.append(ARCHIVE)
    server.manifests[ARCHIVE.replace(".tar.gz", ".json")] = '{"backup_type": "pre-deploy"}'
    return server


def _backup(server: FakeServer, recorder: Any, _root: Path) -> Any:
    return create_backup(cast(Any, server), backup_type="manual", on_progress=recorder)


def _restore(server: FakeServer, recorder: Any, _root: Path) -> Any:
    return restore_from_archive(cast(Any, server), ARCHIVE, on_progress=recorder)


def _rollback(server: FakeServer, recorder: Any, _root: Path) -> Any:
    return rollback(cast(Any, server), backup_path=ARCHIVE, on_progress=recorder)


def _push(server: FakeServer, recorder: Any, root: Path) -> Any:
    return push_deploy(cast(Any, server), root, "203.0.113.7", on_progress=recorder)


Operation = Callable[[FakeServer, Any, Path], Any]

CASES: list[tuple[str, Operation, tuple[str, str]]] = [
    *[("backup", _backup, e) for e in BACKUP_EVENTS],
    *[("restore", _restore, e) for e in RESTORE_EVENTS],
    *[("rollback", _rollback, e) for e in [("find_backup", "done"), *RESTORE_EVENTS]],
    *[("push", _push, e) for e in PUSH_EVENTS],
]
OPERATIONS: list[tuple[str, Operation]] = [
    ("backup", _backup),
    ("restore", _restore),
    ("rollback", _rollback),
    ("push", _push),
]


def _first(server: FakeServer, needle: str) -> int:
    return next(i for i, c in enumerate(server.commands) if needle in c)


@pytest.mark.parametrize(
    ("name", "operation", "event"),
    CASES,
    ids=[f"{n}-{s}:{st}" for n, _op, (s, st) in CASES],
)
def test_a_client_that_dies_with_its_connection_never_leaves_the_site_down(
    tmp_path: Path, name: str, operation: Operation, event: tuple[str, str]
) -> None:
    """Laptop sleep, closed terminal or lost network: no client code runs after this point."""
    server = _server()
    with pytest.raises((Killed, ConnectionLost)):
        operation(server, EventRecorder(kill_at=event, drop=server), tmp_path)
    server.reconnect()
    assert server.web_active or server.guard_pending(), (
        f"{name} died at {event}: dango-web is stopped and nothing on the server will start it"
    )


@pytest.mark.parametrize(("name", "operation"), OPERATIONS, ids=[n for n, _ in OPERATIONS])
def test_the_guard_is_armed_before_anything_is_stopped(
    tmp_path: Path, name: str, operation: Operation
) -> None:
    server = _server()
    operation(server, EventRecorder(), tmp_path)
    armed = _first(server, f"--unit={SERVICE_GUARD_PREFIX}-")
    stops = [
        i
        for i, c in enumerate(server.commands)
        if c == "systemctl stop dango-web" or " stop metabase" in c
    ]
    assert stops, f"{name}: the fake saw no stop"
    assert armed < min(stops), f"{name}: services were stopped before the guard was armed"


@pytest.mark.parametrize(("name", "operation"), OPERATIONS, ids=[n for n, _ in OPERATIONS])
def test_a_finished_run_leaves_no_guard_behind(
    tmp_path: Path, name: str, operation: Operation
) -> None:
    server = _server()
    operation(server, EventRecorder(), tmp_path)
    assert server.web_active
    assert not server.guard_pending(), f"{name}: a finished run left its guard armed"


@pytest.mark.parametrize(
    ("name", "operation", "event"),
    CASES,
    ids=[f"{n}-{s}:{st}" for n, _op, (s, st) in CASES],
)
def test_an_interrupted_live_client_starts_the_site_itself_and_disarms(
    tmp_path: Path, name: str, operation: Operation, event: tuple[str, str]
) -> None:
    """Ctrl-C or an error: the client's own cleanup runs, so no guard is left to fire later."""
    server = _server()
    with pytest.raises(Killed):
        operation(server, EventRecorder(kill_at=event), tmp_path)
    assert server.web_active, f"{name} at {event}: the site was left stopped"
    assert not server.guard_pending(), f"{name} at {event}: the guard was left armed"


def test_a_backup_that_keeps_services_stopped_arms_no_guard_of_its_own() -> None:
    """``restart_services=False``: the caller (push, restore, resize) owns the restart."""
    server = _server()
    create_backup(cast(Any, server), backup_type="pre-resize", restart_services=False)
    assert not any(SERVICE_GUARD_PREFIX in c for c in server.commands)


def test_a_push_refused_by_the_lock_arms_no_guard(tmp_path: Path) -> None:
    from dango.exceptions import CloudProvisioningError

    server = _server()
    server.lock = '{"deployer": "someone@elsewhere", "started_at": "", "expires_at": "2999-01-01"}'
    with pytest.raises(CloudProvisioningError, match="Deploy lock held"):
        _push(server, EventRecorder(), tmp_path)
    assert not any(SERVICE_GUARD_PREFIX in c for c in server.commands)
    assert server.web_active


def test_a_new_run_disarms_the_guard_of_an_earlier_dead_run(tmp_path: Path) -> None:
    """A guard left by a dead run must not fire in the middle of the next run."""
    server = _server()
    with pytest.raises((Killed, ConnectionLost)):
        _restore(server, EventRecorder(kill_at=("restore_files", "running"), drop=server), tmp_path)
    server.reconnect()
    stale = set(server.guards)
    assert stale
    _restore(server, EventRecorder(), tmp_path)
    assert not (server.guards & stale)
    assert server.web_active
