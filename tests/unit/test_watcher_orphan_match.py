"""tests/unit/test_watcher_orphan_match.py

The orphaned-watcher cleanup only matches the watcher of exactly this project directory.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest

from dango.platform.local.watcher_lifecycle import kill_orphan_watchers, start_file_watcher

pytestmark = pytest.mark.unit

_KILL = "dango.platform.local.watcher_lifecycle.kill_process"
_STAND_IN = "import time\nprint('ready', flush=True)\ntime.sleep(60)\n"


@pytest.fixture
def projects(tmp_path: Path) -> Path:
    """A parent directory with spaces holding `shop` and its look-alike neighbours."""
    parent = tmp_path / "my projects"
    for name in ("shop", "shop-dev", "shop2", "shop_backup", "shop dev", "shop/sub"):
        (parent / name).mkdir(parents=True, exist_ok=True)
    return parent


@pytest.fixture
def start_stand_in(tmp_path: Path) -> Iterator[object]:
    """Start a real child with the watcher's command line: `python watcher_runner.py <root>`."""
    runner = tmp_path / "installed here" / "watcher_runner.py"
    runner.parent.mkdir()
    runner.write_text(_STAND_IN, encoding="utf-8")
    children: list[subprocess.Popen[str]] = []

    def start(root_arg: str, cwd: Path | None = None) -> subprocess.Popen[str]:
        child = subprocess.Popen(
            [sys.executable, str(runner), root_arg],
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=cwd,
        )
        children.append(child)
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "ready"
        return child

    yield start
    for child in children:
        child.kill()
        child.wait(timeout=20)
        assert child.stdout is not None
        child.stdout.close()


def _matches(project_root: Path, pid: int, cmdline: list[str]) -> bool:
    """Run the cleanup over this one process only (never a scan of the machine)."""
    proc = MagicMock()
    proc.pid = pid
    proc.info = {"pid": pid, "cmdline": cmdline}
    with (
        patch("psutil.process_iter", return_value=[proc]),
        patch(_KILL, return_value=True) as kill,
    ):
        count = kill_orphan_watchers(project_root)
    if count:
        kill.assert_called_once_with(pid)
    else:
        kill.assert_not_called()
    return bool(count)


def _matches_child(project_root: Path, child: subprocess.Popen[str]) -> bool:
    """The same, with the command line the operating system reports for a real child."""
    return _matches(project_root, child.pid, psutil.Process(child.pid).cmdline())


def test_the_command_line_start_file_watcher_uses_is_matched(projects: Path) -> None:
    """The matcher and the spawn must agree, or `dango stop` would miss its own orphans."""
    proc = MagicMock()
    proc.pid = os.getpid()
    proc.poll.return_value = None
    lifecycle = "dango.platform.local.watcher_lifecycle"
    with (
        patch(f"{lifecycle}.subprocess.Popen", return_value=proc) as popen,
        patch(f"{lifecycle}.time"),
    ):
        start_file_watcher(projects / "shop")

    assert _matches(projects / "shop", 4242, popen.call_args.args[0])


def test_own_watcher_in_a_path_with_spaces(projects: Path, start_stand_in) -> None:
    child = start_stand_in(str(projects / "shop"))

    assert _matches_child(projects / "shop", child)


@pytest.mark.parametrize("other", ["shop-dev", "shop2", "shop_backup", "shop dev", "shop/sub"])
def test_another_directory_sharing_the_prefix_is_left_alone(
    projects: Path, start_stand_in, other: str
) -> None:
    child = start_stand_in(str(projects / other))

    assert not _matches_child(projects / "shop", child)


def test_parent_directory_watcher_is_left_alone(projects: Path, start_stand_in) -> None:
    child = start_stand_in(str(projects / "shop"))

    assert not _matches_child(projects / "shop" / "sub", child)


def test_trailing_separator(projects: Path, start_stand_in) -> None:
    child = start_stand_in(str(projects / "shop") + os.sep)

    assert _matches_child(projects / "shop", child)


def test_symlinked_directory_on_either_side(projects: Path, start_stand_in) -> None:
    link = projects / "link to shop"
    link.symlink_to(projects / "shop", target_is_directory=True)

    assert _matches_child(projects / "shop", start_stand_in(str(link)))
    assert _matches_child(link, start_stand_in(str(projects / "shop")))


def test_letter_case_follows_the_operating_system(projects: Path) -> None:
    """Windows paths ignore case; elsewhere a different spelling is not proof."""
    cmdline = ["python", "watcher_runner.py", str(projects / "shop").upper()]

    assert _matches(projects / "shop", 4242, cmdline) is (os.name == "nt")


def test_relative_argument_proves_nothing(
    projects: Path, monkeypatch: pytest.MonkeyPatch, start_stand_in
) -> None:
    """A relative path belongs to the other process's working directory, not to ours."""
    (projects / "elsewhere" / "shop").mkdir(parents=True)
    child = start_stand_in("shop", cwd=projects / "elsewhere")
    monkeypatch.chdir(projects)

    assert not _matches_child(projects / "shop", child)


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["python", "other.py", "{root}"], id="another-script"),
        pytest.param(["python", "not_watcher_runner.py", "{root}"], id="similar-script-name"),
        pytest.param(["tail", "-f", "watcher_runner.py", "{root}"], id="script-only-mentioned"),
        pytest.param(["python", "watcher_runner.py", "--root={root}"], id="path-inside-argument"),
        pytest.param(["python", "watcher_runner.py", "{root}", "x"], id="extra-argument"),
        pytest.param(["python", "watcher_runner.py"], id="no-directory"),
    ],
)
def test_only_the_watcher_command_line_matches(projects: Path, argv: list[str]) -> None:
    root = projects / "shop"

    assert not _matches(root, 4242, [arg.format(root=root) for arg in argv])


def test_argument_that_is_not_a_usable_path_is_skipped(projects: Path) -> None:
    cmdline = ["python", "watcher_runner.py", str(projects / "shop") + "\0"]

    assert not _matches(projects / "shop", 4242, cmdline)
