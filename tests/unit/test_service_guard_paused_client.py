"""tests/unit/test_service_guard_paused_client.py

A paused client (a laptop that slept) stops once the server has started the site without it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from dango.exceptions import CloudProvisioningError
from dango.platform.cloud.backup import ComposeStopError, create_backup, restore_from_archive
from dango.platform.cloud.backup import rollback as rollback_backup
from dango.platform.cloud.deployer import push_deploy
from tests.factories.interruption_fakes import (
    BACKUP_DIR,
    FakeServer,
    distinct_backup_names,
)
from tests.unit.test_interruption_matrix_create_backup import EVENTS as BACKUP_EVENTS
from tests.unit.test_interruption_matrix_push_deploy import EVENTS as PUSH_EVENTS
from tests.unit.test_interruption_matrix_push_deploy import _fake_sync
from tests.unit.test_interruption_matrix_restore import EVENTS as RESTORE_EVENTS

pytestmark = pytest.mark.unit

ARCHIVE = f"{BACKUP_DIR}/backup-20260101-000000.tar.gz"
FIRED = "started the site again while this command was paused"
OWN_START = {("start_services", "running"), ("start_services", "done")}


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


class PauseAt:
    """``on_progress`` that records events; at *at*, the client "sleeps" and the guard fires."""

    def __init__(self, server: FakeServer, at: tuple[str, str] | None = None) -> None:
        self.server = server
        self.at = at
        self.events: list[tuple[str, str]] = []

    def __call__(self, step: str, status: str) -> None:
        self.events.append((step, status))
        if (step, status) == self.at:
            self.at = None
            self.server.fire_guards()

    def after(self, event: tuple[str, str]) -> set[tuple[str, str]]:
        return set(self.events[self.events.index(event) + 1 :])


def _backup(server: FakeServer, rec: Any, _root: Path) -> Any:
    return create_backup(cast(Any, server), backup_type="manual", on_progress=rec)


def _restore(server: FakeServer, rec: Any, _root: Path) -> Any:
    return restore_from_archive(cast(Any, server), ARCHIVE, on_progress=rec)


def _rollback(server: FakeServer, rec: Any, _root: Path) -> Any:
    return rollback_backup(cast(Any, server), backup_path=ARCHIVE, on_progress=rec)


def _push(server: FakeServer, rec: Any, root: Path) -> Any:
    return push_deploy(cast(Any, server), root, "203.0.113.7", on_progress=rec)


Operation = Callable[[FakeServer, Any, Path], Any]


def _between(events: list[tuple[str, str]], first: tuple[str, str]) -> list[tuple[str, str]]:
    """Events from *first* (the first one after the guard is armed) up to the last step's end.

    The last step's ``done`` is left out: no step follows it, only the client's own start.
    """
    start = events.index(first)
    end = events.index(("start_services", "running"))
    return events[start : end - 1]


def _last_step_done(events: list[tuple[str, str]]) -> tuple[str, str]:
    return events[events.index(("start_services", "running")) - 1]


CASES: list[tuple[str, Operation, tuple[str, str]]] = [
    *[("backup", _backup, e) for e in _between(BACKUP_EVENTS, ("stop_services", "running"))],
    *[
        ("restore", _restore, e)
        for e in _between(RESTORE_EVENTS, ("pre_restore_backup", "running"))
    ],
    *[
        ("rollback", _rollback, e)
        for e in _between(RESTORE_EVENTS, ("pre_restore_backup", "running"))
    ],
    *[("push", _push, e) for e in _between(PUSH_EVENTS, ("stop_web", "running"))],
]
OPERATIONS: list[tuple[str, Operation]] = [
    ("backup", _backup),
    ("restore", _restore),
    ("rollback", _rollback),
    ("push", _push),
]
BEFORE_THE_COPY = RESTORE_EVENTS[: RESTORE_EVENTS.index(("restore_files", "running")) + 1]


@pytest.mark.parametrize(
    ("name", "operation", "event"),
    CASES,
    ids=[f"{n}-{s}:{st}" for n, _op, (s, st) in CASES],
)
def test_a_client_that_wakes_after_the_guard_fired_stops_before_the_next_step(
    tmp_path: Path, name: str, operation: Operation, event: tuple[str, str]
) -> None:
    """The site runs again: going on would copy files under the running web app and Metabase."""
    server = _server()
    rec = PauseAt(server, event)
    with pytest.raises(CloudProvisioningError, match=FIRED):
        operation(server, rec, tmp_path)
    assert rec.after(event) <= OWN_START, f"{name} went on after {event}: {rec.after(event)}"
    assert server.web_active
    assert not server.guard_pending(), f"{name}: a guard was left armed"
    if name in ("restore", "rollback") and event in BEFORE_THE_COPY:
        assert server.live_data == "live", f"{name} copied the backup over the running site"
    if name == "push":
        assert server.journal_records()[-1]["success"] is False


@pytest.mark.parametrize(("name", "operation"), OPERATIONS, ids=[n for n, _ in OPERATIONS])
def test_the_message_says_what_happened_and_what_to_do(
    tmp_path: Path, name: str, operation: Operation
) -> None:
    server = _server()
    first = {
        "backup": ("stop_services", "done"),
        "restore": ("stop_services", "done"),
        "rollback": ("stop_services", "done"),
        "push": ("stop_web", "done"),
    }[name]
    with pytest.raises(CloudProvisioningError) as caught:
        operation(server, PauseAt(server, first), tmp_path)
    text = " ".join(str(caught.value).split())
    assert FIRED in text
    assert "dango remote status" in text
    assert "run the command again" in text


def test_a_pause_while_the_restore_prepares_its_copy_stops_before_the_copy(tmp_path: Path) -> None:
    """Inside one step: the guard fires after the step began but before the files are copied."""
    server = _server()
    server.fire_after = "dango-restore-kept"
    with pytest.raises(CloudProvisioningError, match=FIRED):
        _restore(server, PauseAt(server), tmp_path)
    assert server.live_data == "live"


@pytest.mark.parametrize(
    ("name", "operation"), [("backup", _backup), ("push", _push), ("restore", _restore)]
)
def test_an_archive_made_while_the_site_started_again_is_not_kept(
    tmp_path: Path, name: str, operation: Operation
) -> None:
    """It may hold files from before and after the site started: never offer it for a rollback."""
    server = _server()
    server.fire_after = "tar -czf"
    with pytest.raises(CloudProvisioningError, match=FIRED) as caught:
        operation(server, PauseAt(server), tmp_path)
    assert server.complete_archives() == [ARCHIVE], f"{name} kept the archive made in the pause"
    assert server.live_data == "live"
    assert server.partial_archives() == []
    assert "backup" in str(caught.value)


LAST_STEP = {
    "backup": _last_step_done(BACKUP_EVENTS),
    "restore": _last_step_done(RESTORE_EVENTS),
    "rollback": _last_step_done(RESTORE_EVENTS),
    "push": _last_step_done(PUSH_EVENTS),
}


@pytest.mark.parametrize(("name", "operation"), OPERATIONS, ids=[n for n, _ in OPERATIONS])
def test_a_pause_after_the_last_step_finishes_normally(
    tmp_path: Path, name: str, operation: Operation
) -> None:
    """Every change was made while the site was stopped; only the client's own start is left."""
    server = _server()
    rec = PauseAt(server, LAST_STEP[name])
    operation(server, rec, tmp_path)
    assert ("start_services", "done") in rec.events
    assert server.web_active
    assert not server.guard_pending()


@pytest.mark.parametrize(("name", "operation"), OPERATIONS, ids=[n for n, _ in OPERATIONS])
def test_a_pause_during_the_clients_own_start_is_not_an_error(
    tmp_path: Path, name: str, operation: Operation
) -> None:
    """Every change is made by then; the guard and the client both start the same site."""
    server = _server()
    rec = PauseAt(server, ("start_services", "running"))
    operation(server, rec, tmp_path)
    assert ("start_services", "done") in rec.events
    assert server.web_active
    assert not server.guard_pending()


def test_a_backup_that_stopped_nothing_leaves_no_guard(tmp_path: Path) -> None:
    """Metabase could not be stopped, so nothing is down: a guard left behind would later start a
    site that someone stopped on purpose."""
    server = _server()
    with (
        patch(
            "dango.platform.cloud.backup.stop_services",
            side_effect=ComposeStopError("Metabase could not be stopped"),
        ),
        pytest.raises(ComposeStopError),
    ):
        _backup(server, PauseAt(server), tmp_path)
    assert any("systemd-run" in c for c in server.commands), "the guard was never armed"
    assert not server.guard_pending()


# ---- restore: the check and the copy are one server command; the stop names the safety backup


def _restores_warehouse(command: str) -> bool:
    """The restore's file copy (the same test the fake uses to mark the warehouse restored)."""
    return (
        "runuser" in command
        and " cp " in command
        and "/srv/dango/project/data/warehouse.duckdb" in command
    )


def _restores_metabase(command: str) -> bool:
    return "Refusing to write through a symlink" in command


def _safety_backup_named(server: FakeServer, text: str) -> str:
    """The safety backup the message names; it must be a complete archive on the server."""
    named = [p for p in server.complete_archives() if p != ARCHIVE and p in text]
    assert len(named) == 1, f"the message does not name the safety backup: {text}"
    assert f"dango remote rollback --backup {named[0]}" in text
    return named[0]


@pytest.mark.parametrize(("name", "operation"), [("restore", _restore), ("rollback", _rollback)])
def test_a_sleep_between_the_last_check_and_the_file_copy_copies_nothing(
    tmp_path: Path, name: str, operation: Operation
) -> None:
    """The guard fires in the moment between the client's last check and its copy command."""
    server = _server()
    server.fire_before = _restores_warehouse
    with pytest.raises(CloudProvisioningError, match=FIRED) as caught:
        operation(server, PauseAt(server), tmp_path)
    assert server.fire_before is None, "the copy command never ran"
    assert server.live_data == "live", f"{name} copied the backup over the running site"
    text = " ".join(str(caught.value).split())
    assert "made no further changes" in text
    assert "partly applied" not in text
    _safety_backup_named(server, text)


def test_a_sleep_between_the_last_check_and_the_metabase_copy_copies_nothing(
    tmp_path: Path,
) -> None:
    server = _server()
    server.metabase_volume = "/var/lib/docker/volumes/dango-x_metabase-data/_data"
    server.fire_before = _restores_metabase
    with pytest.raises(CloudProvisioningError, match=FIRED) as caught:
        _restore(server, PauseAt(server), tmp_path)
    assert server.fire_before is None, "the Metabase copy command never ran"
    assert server.metabase_data == "live", "Metabase's file was replaced under the running site"
    assert server.live_data == "restored"
    text = " ".join(str(caught.value).split())
    assert "partly applied" in text
    assert "made no further changes" not in text
    _safety_backup_named(server, text)


def test_a_restore_stopped_after_its_file_copy_says_it_may_be_partly_applied(
    tmp_path: Path,
) -> None:
    server = _server()
    with pytest.raises(CloudProvisioningError, match=FIRED) as caught:
        _restore(server, PauseAt(server, ("restore_files", "done")), tmp_path)
    text = " ".join(str(caught.value).split())
    assert "partly applied" in text
    assert "made no further changes" not in text
    _safety_backup_named(server, text)


@pytest.mark.parametrize("at", [("pre_restore_backup", "done"), ("stop_services", "done")])
def test_a_restore_stopped_before_its_copy_names_the_safety_backup(
    tmp_path: Path, at: tuple[str, str]
) -> None:
    """A plain `dango remote rollback` never picks a safety backup, so the message must name it."""
    server = _server()
    with pytest.raises(CloudProvisioningError, match=FIRED) as caught:
        _restore(server, PauseAt(server, at), tmp_path)
    text = " ".join(str(caught.value).split())
    assert "partly applied" not in text
    _safety_backup_named(server, text)


def _macro_sync(*args: Any, **kwargs: Any) -> Any:
    """The test push's sync, but a macro changed: push runs a full `dbt run`."""
    return dataclasses.replace(_fake_sync(*args, **kwargs), has_macro_changes=True)


@pytest.mark.parametrize("full_rebuild", [False, True], ids=["selected-models", "full-rebuild"])
def test_a_sleep_between_the_last_check_and_push_dbt_run_runs_nothing(
    tmp_path: Path, full_rebuild: bool
) -> None:
    """Push's dbt run writes the warehouse: its check runs in the same server command."""
    server = _server()
    server.fire_before = lambda command: "/dbt run " in command
    rec = PauseAt(server)
    sync = _macro_sync if full_rebuild else _fake_sync
    with (
        patch("dango.platform.cloud.file_sync.sync_project_files", side_effect=sync),
        pytest.raises(CloudProvisioningError, match=FIRED),
    ):
        _push(server, rec, tmp_path)
    dbt_run = [c for c in server.commands if "/dbt run " in c]
    assert len(dbt_run) == 1
    assert ("--select" not in dbt_run[0]) is full_rebuild, "the wrong dbt run branch ran"
    assert server.fire_before is None, "the dbt run command never ran"
    assert server.dbt_runs == 0, "dbt run ran under the running site"
