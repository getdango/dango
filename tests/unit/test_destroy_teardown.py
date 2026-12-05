"""tests/unit/test_destroy_teardown.py

BYOS ``deploy destroy`` finishes only when this project's containers and volumes are gone.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import Result

from tests.factories.destroy_server import OTHER, PROJECT, DestroyServer, run_destroy

pytestmark = pytest.mark.unit

_CONTAINER = f"{PROJECT}-metabase-1"
_STOPPED = f"{PROJECT}-dbt-docs-1"
_VOLUME = f"{PROJECT}_metabase-data"


def _flat(result: Result) -> str:
    return " ".join(result.output.split())


def _incomplete(result: Result, cloud_yml: Path, server: DestroyServer) -> str:
    out = _flat(result)
    assert result.exit_code != 0, out
    assert cloud_yml.exists(), out
    assert "deployment destroyed" not in out
    assert ".dango/cloud.yml was kept" in out
    assert not server.removed_server_files()
    assert not any("userdel" in c or "rm -f /etc/systemd" in c for c in server.commands)
    # dango-web is started again after the stop.
    assert server.events[-1] == "web:start"
    return out


def _finished(result: Result, cloud_yml: Path, server: DestroyServer) -> str:
    out = _flat(result)
    assert result.exit_code == 0, out
    assert not cloud_yml.exists(), out
    assert "BYOS deployment destroyed" in out
    assert server.removed_server_files()
    return out


def _removal_commands(out: str, project: str = PROJECT) -> None:
    """A command is printed for containers only; volumes are named and left to the user."""
    command = (
        f"docker ps -aq --filter label=com.docker.compose.project={project} | xargs -r docker rm -f"
    )
    assert (command in out) == (f"container {project}" in out), out
    assert "docker volume rm" not in out, out
    advice = "hold this deployment's data" in out
    assert advice == (f"volume {project}" in out), out


@pytest.mark.parametrize("helper", [False, True])
def test_a_failed_teardown_is_not_a_destroy(tmp_path: Path, helper: bool) -> None:
    server = DestroyServer(tmp_path, helper=helper)
    server.stack()
    server.set_docker(down_rc=17)
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert "exit 17" in out and "device or resource busy" in out and "retry" in out
    assert _CONTAINER in out and _VOLUME in out
    _removal_commands(out)

    server.set_docker(down_rc=0)
    _finished(*run_destroy(server, tmp_path), server)
    assert server.docker()["volumes"] == {}


def test_a_stopped_docker_daemon_is_not_a_destroy(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    server.stack()
    server.set_docker(daemon=False)
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert "Cannot connect to the Docker daemon" in out
    assert "could not be checked" in out and "systemctl status docker" in out

    server.set_docker(daemon=True)
    _finished(*run_destroy(server, tmp_path), server)


def test_a_failed_teardown_with_nothing_left_names_the_compose_file(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    server.set_docker(down_rc=1)
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert "remove /srv/dango/project/docker-compose.yml on the server" in out

    (server.project / "docker-compose.yml").unlink()
    _finished(*run_destroy(server, tmp_path), server)


@pytest.mark.parametrize("helper", [False, True])
def test_a_volume_that_survives_a_successful_down_is_reported(tmp_path: Path, helper: bool) -> None:
    server = DestroyServer(tmp_path, helper=helper)
    server.stack()
    server.set_docker(held=[_VOLUME])
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert f"volume {_VOLUME}" in out and f"container {_CONTAINER}" not in out
    assert "still on the server" in out
    _removal_commands(out)

    server.set_docker(held=[], volumes={})
    _finished(*run_destroy(server, tmp_path), server)


def test_containers_without_a_compose_file_are_listed_not_removed(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    server.stack()
    (server.project / "docker-compose.yml").unlink()
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert not server.downs()
    assert f"container {_CONTAINER}" in out and f"container {_STOPPED}" in out
    assert f"volume {_VOLUME}" in out
    _removal_commands(out)
    assert len(server.docker()["containers"]) == 2


def test_a_stopped_container_alone_is_reported(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    (server.project / "docker-compose.yml").unlink()
    server.set_docker(containers={_STOPPED: [PROJECT, False]})
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert _STOPPED in out


def test_no_compose_file_and_no_stack_is_nothing_to_tear_down(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    (server.project / "docker-compose.yml").unlink()
    out = _finished(*run_destroy(server, tmp_path), server)
    assert not server.downs()
    assert "No Docker teardown to run" in out


def test_a_never_created_stack_is_destroyed(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    _finished(*run_destroy(server, tmp_path), server)


@pytest.mark.parametrize("helper", [False, True])
def test_a_stack_is_torn_down_and_other_projects_are_left_alone(
    tmp_path: Path, helper: bool
) -> None:
    server = DestroyServer(tmp_path, helper=helper)
    server.stack()
    server.stack(OTHER)
    out = _finished(*run_destroy(server, tmp_path), server)
    assert OTHER not in out
    state = server.docker()
    assert sorted(v[0] for v in state["containers"].values()) == [OTHER, OTHER]
    assert list(state["volumes"].values()) == [OTHER]
    assert len(server.downs()) == 1
    assert not [c for c in state["calls"] if OTHER in " ".join(c)]


def test_a_server_without_docker_or_volume_data_is_destroyed(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    server.uninstall_docker()
    out = _finished(*run_destroy(server, tmp_path), server)
    assert "No Docker teardown to run" in out


def test_volume_data_left_by_a_removed_docker_is_reported(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    server.uninstall_docker()
    volumes = server.root / "var" / "lib" / "docker" / "volumes"
    (volumes / _VOLUME).mkdir(parents=True)
    (volumes / f"{OTHER}_metabase-data").mkdir()
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert f"volume {_VOLUME}" in out and OTHER not in out
    assert "Docker is not installed" in out and "Reinstall Docker" in out


def test_a_listing_that_fails_is_not_nothing_left(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path)
    server.set_docker(volume_ls_rc=1)
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert "could not be checked" in out and "volume ls failed" in out


@pytest.mark.parametrize("gone", ["docker-compose.yml", "project", "build", "metabase", "all"])
def test_a_helper_without_its_files_does_not_stop_every_run(tmp_path: Path, gone: str) -> None:
    server = DestroyServer(tmp_path, helper=True)
    targets = {
        "docker-compose.yml": [server.compose / "docker-compose.yml"],
        "project": [server.compose / "project"],
        "build": [server.compose / "build"],
        "metabase": [server.srv / "metabase"],
        "all": [
            server.compose / "docker-compose.yml",
            server.compose / "project",
            server.compose / "build",
            server.srv / "metabase",
        ],
    }[gone]
    for target in targets:
        target.rmdir() if target.is_dir() else target.unlink()
    _finished(*run_destroy(server, tmp_path), server)
    assert "helper:destroy" not in server.events


def test_a_rerun_completes_after_an_interrupted_file_removal(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path, helper=True)
    server.stack()
    server.interrupt_rm = ["compose/docker-compose.yml", "compose/build", "project"]
    first, cloud_yml = run_destroy(server, tmp_path)
    assert first.exit_code != 0 and cloud_yml.exists()
    assert (server.compose / "active").exists()

    _finished(*run_destroy(server, tmp_path), server)


def test_a_helper_stack_without_its_files_is_listed(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path, helper=True)
    server.stack()
    (server.compose / "docker-compose.yml").unlink()
    out = _incomplete(*run_destroy(server, tmp_path), server)
    assert _VOLUME in out
    _removal_commands(out)


def test_the_name_the_helper_is_pinned_to_is_checked(tmp_path: Path) -> None:
    server = DestroyServer(tmp_path, helper=True)
    server.set_docker(held=[_VOLUME])
    server.stack()
    # project.yml now names something else; the helper still uses its pinned name.
    out = _incomplete(*run_destroy(server, tmp_path, server_name="dango-11111111"), server)
    assert _VOLUME in out
    _removal_commands(out)


@pytest.mark.parametrize("source", ["local project id", "server path hash"])
def test_a_stack_under_this_projects_other_names_is_found(tmp_path: Path, source: str) -> None:
    from dango.platform.docker import _legacy_path_hash

    server = DestroyServer(tmp_path)
    (server.project / "docker-compose.yml").unlink()
    if source == "local project id":
        (tmp_path / ".dango").mkdir()
        (tmp_path / ".dango" / "project.yml").write_text(
            "project:\n  id: feedc0de00000000\n", encoding="utf-8"
        )
        name = "dango-feedc0de"
    else:
        name = f"dango-{_legacy_path_hash('/srv/dango/project')}"
    server.stack(name)
    # The server's project.yml gave another name, as when it cannot be read.
    out = _incomplete(*run_destroy(server, tmp_path, server_name="dango-11111111"), server)
    assert f"{name}_metabase-data" in out
    _removal_commands(out, name)
