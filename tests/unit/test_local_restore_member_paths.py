"""tests/unit/test_local_restore_member_paths.py

A local restore works on Windows and POSIX, and writes only plain member names that stay inside the project.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from tests.factories.backup_shell import duckdb_state, make_duckdb, make_sqlite, sqlite_values

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_OK = "scripts/ok.py"


@pytest.fixture(autouse=True)
def _own_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    monkeypatch.delenv("DANGO_CLOUD_MODE", raising=False)


def _archive(tmp_path: Path, members: dict[str, bytes]) -> Path:
    archive = tmp_path / "backup-1.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(f"backup-1/{name}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return archive


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / ".dango").mkdir(parents=True)
    return project


def _restore(project: Path, archive: Path) -> Any:
    from dango.cli.commands.local_backup import backup_group

    with patch("dango.cli.commands.local_backup.require_project_context", return_value=project):
        return CliRunner().invoke(
            backup_group, ["restore", str(archive), "--yes"], obj={"project_root": project}
        )


def _joined(output: str) -> str:
    """Output without colour codes or line breaks (long names are folded by the console)."""
    return re.sub(r"\x1b\[[0-9;]*m", "", output).replace("\n", "")


def _written(tmp_path: Path) -> set[str]:
    """Every file below *tmp_path* except the archive, the home and the project's ``.dango``."""
    found = set()
    for dirpath, _dirs, files in os.walk(tmp_path):
        for name in files:
            rel = (Path(dirpath) / name).relative_to(tmp_path).as_posix()
            if not rel.startswith(("home/", "project/.dango/")) and rel != "backup-1.tar.gz":
                found.add(rel)
    return found


# --- member names -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "data/../.env",
        "data/../dango_hooks/run.py",
        "data/uploads/../../.dlt/secrets.toml",
        "data/..",
        "data/../../outside.txt",
    ],
)
def test_a_member_name_with_dot_dot_is_not_written(tmp_path: Path, name: str) -> None:
    project = _project(tmp_path)
    result = _restore(project, _archive(tmp_path, {name: b"planted", _OK: b"ok"}))
    output = _joined(result.output)
    assert _written(tmp_path) == {f"project/{_OK}"}, output
    assert result.exit_code != 0 and "Restore incomplete" in output, output
    assert name in output


@pytest.mark.parametrize(
    "template",
    [
        "{posix}/outside.txt",  # absolute (with a drive letter on Windows)
        "{native}{sep}outside.txt",
        "C:/dango-outside.txt",
        "C:\\dango-outside.txt",
        "C:dango-outside.txt",
        "\\\\dango-test-host\\share\\x",
        "//dango-test-host/share/x",
        "data\\..\\.env",
        "Data/x.txt",  # the allow-list is exact about case
        ".DANGO/auth.yml",
        ".ENV",
    ],
)
def test_a_name_that_is_not_a_backup_path_is_rejected(tmp_path: Path, template: str) -> None:
    project = _project(tmp_path)
    name = template.format(posix=tmp_path.as_posix(), native=str(tmp_path), sep=os.sep)
    real_resolve = Path.resolve
    resolved: list[str] = []

    def resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        resolved.append(str(self))
        if "dango-test-host" in str(self):
            return self  # never contact a network host from a test
        return real_resolve(self, *args, **kwargs)

    with patch.object(Path, "resolve", resolve):
        result = _restore(project, _archive(tmp_path, {name: b"planted", _OK: b"ok"}))
    output = _joined(result.output)
    assert result.exit_code == 0 and "Restore complete" in output, output
    assert _written(tmp_path) == {f"project/{_OK}"}
    assert not (project / ".dango" / "auth.yml").exists()
    # A network name must not even be looked up: on Windows that contacts the host.
    assert not [p for p in resolved if "dango-test-host" in p], resolved


def test_backslashes_inside_a_name_never_leave_the_data_directory(tmp_path: Path) -> None:
    project = _project(tmp_path)
    name = "data/..\\..\\outside.txt"
    result = _restore(project, _archive(tmp_path, {name: b"x", _OK: b"ok"}))
    written = _written(tmp_path)
    if os.name == "nt":  # a separator there: refused
        assert result.exit_code != 0 and written == {f"project/{_OK}"}, result.output
    else:  # an ordinary character in a POSIX file name
        assert result.exit_code == 0, result.output
        assert written == {f"project/{_OK}", f"project/{name}"}


@pytest.mark.parametrize(
    "name",
    [
        "data/uploads/NUL.txt",
        "data/uploads/com1",
        "data/uploads/trailing.",
        "data/uploads/trailing ",
        "data/uploads/file.csv:stream",
    ],
)
def test_a_name_windows_cannot_hold_is_refused_only_there(tmp_path: Path, name: str) -> None:
    project = _project(tmp_path)
    result = _restore(project, _archive(tmp_path, {name: b"x", _OK: b"ok"}))
    output = _joined(result.output)
    if os.name == "nt":
        assert result.exit_code != 0 and "Restore incomplete" in output, output
        assert name in output
        assert _written(tmp_path) == {f"project/{_OK}"}
    else:
        assert result.exit_code == 0, output
        assert (project / name).read_bytes() == b"x"


# --- links ---------------------------------------------------------------------------------------


def test_a_directory_link_to_a_sibling_with_the_same_prefix_is_outside(tmp_path: Path) -> None:
    project = _project(tmp_path)
    sibling = tmp_path / "project-other"
    sibling.mkdir()
    (project / "data").mkdir()
    (project / "data" / "linked").symlink_to(sibling, target_is_directory=True)
    result = _restore(project, _archive(tmp_path, {"data/linked/x.txt": b"x", _OK: b"ok"}))
    assert result.exit_code != 0 and "Restore incomplete" in result.output, result.output
    assert list(sibling.iterdir()) == []
    assert (project / _OK).read_bytes() == b"ok"


def test_a_directory_link_inside_the_project_is_followed(tmp_path: Path) -> None:
    project = _project(tmp_path)
    (project / "data" / "real").mkdir(parents=True)
    (project / "data" / "linked").symlink_to(project / "data" / "real", target_is_directory=True)
    result = _restore(project, _archive(tmp_path, {"data/linked/x.txt": b"x"}))
    assert result.exit_code == 0, result.output
    assert (project / "data" / "real" / "x.txt").read_bytes() == b"x"


# --- the rules themselves, for both path flavours ------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "data/warehouse.duckdb",
        ".dango/auth.db-wal",
        ".dango/logs/audit.jsonl",
        "dbt/models/staging/stg_orders.sql",
        "dbt/models/auxiliary.sql",
        "data/uploads/console.csv",
        "data/uploads/com10.txt",
        "data/uploads/report (1).v2.csv",
        "data/uploads/.hidden",
        "data/uploads/..notes",
        "data/uploads/übersicht.csv",
    ],
)
@pytest.mark.parametrize("windows", [False, True])
def test_ordinary_names_are_accepted(name: str, windows: bool) -> None:
    from dango.cli.commands.local_backup_files import is_safe_member_path

    assert is_safe_member_path(name, windows=windows)


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize(
    "name",
    ["data/..", "data/../x", "data/a/../../x", "..", "data/.", "data/./x", "data//x", "data/x/"],
)
def test_dot_dot_is_refused_everywhere(name: str, windows: bool) -> None:
    """``..`` points elsewhere; an empty or ``.`` part is another spelling of a path (round 2)."""
    from dango.cli.commands.local_backup_files import is_safe_member_path

    assert not is_safe_member_path(name, windows=windows)


@pytest.mark.parametrize(
    "part",
    [
        "a\\b",
        "..\\x",
        "C:",
        "C:x",
        "x:stream",
        "...",
        ".. ",
        "x.",
        "x ",
        "con",
        "CON",
        "prn.txt",
        "Aux.sql",
        "NUL",
        "nul .tar.gz",
        "CONIN$",
        "conout$",
        "COM0",
        "com9.log",
        "LPT1",
        "COM¹",
        "lpt³.txt",
        "a<b",
        "a>b",
        'a"b',
        "a|b",
        "a?b",
        "a*b",
        "a\x01b",
        "a\x1fb",
    ],
)
def test_windows_only_refusals(part: str) -> None:
    from dango.cli.commands.local_backup_files import is_safe_member_path

    for name in (f"data/{part}", f"data/{part}/file.csv"):
        assert not is_safe_member_path(name, windows=True), name
        assert is_safe_member_path(name, windows=False), name


def test_the_default_rules_are_those_of_this_platform() -> None:
    from dango.cli.commands.local_backup_files import is_safe_member_path

    assert is_safe_member_path("data/NUL") is (os.name != "nt")


@pytest.mark.parametrize(
    ("dest", "root", "inside"),
    [
        (PureWindowsPath("C:/proj/data/x"), PureWindowsPath("C:/proj"), True),
        (PureWindowsPath("c:/PROJ/data/x"), PureWindowsPath("C:/proj"), True),
        (PureWindowsPath("C:/proj-other/x"), PureWindowsPath("C:/proj"), False),
        (PureWindowsPath("D:/proj/data/x"), PureWindowsPath("C:/proj"), False),
        (PureWindowsPath("C:/proj"), PureWindowsPath("C:/proj"), False),
        (PureWindowsPath("//host/share/proj/x"), PureWindowsPath("//host/share/proj"), True),
        (PureWindowsPath("//other/share/proj/x"), PureWindowsPath("//host/share/proj"), False),
        (PureWindowsPath("//./NUL"), PureWindowsPath("C:/proj"), False),
        (PurePosixPath("/srv/proj/data/x"), PurePosixPath("/srv/proj"), True),
        (PurePosixPath("/srv/PROJ/data/x"), PurePosixPath("/srv/proj"), False),
        (PurePosixPath("/srv/proj-other/x"), PurePosixPath("/srv/proj"), False),
        (PurePosixPath("/srv/proj"), PurePosixPath("/srv/proj"), False),
        (PurePosixPath("/etc/passwd"), PurePosixPath("/srv/proj"), False),
        (PurePosixPath("/srv/proj/x"), PurePosixPath("/"), True),
    ],
)
def test_containment_follows_the_path_flavour(dest: Any, root: Any, inside: bool) -> None:
    from dango.cli.commands.local_backup_files import is_inside

    assert is_inside(dest, root) is inside


# --- a real restore, through the real command ----------------------------------------------------

_TEXT_FILES = (
    ".dango/logs/audit.jsonl",
    ".dango/logs/activity.jsonl",
    "data/uploads/orders/orders.csv",
    "dbt/models/staging/deep/stg_orders.sql",
    "notebooks/explore.py",
    "custom_sources/mine/__init__.py",
)


def _fill(root: Path, value: str) -> None:
    make_duckdb(root / "data" / "warehouse.duckdb", value)
    make_sqlite(root / ".dango" / "auth.db", value)
    for rel in _TEXT_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"{value}\n".encode())


def _assert_holds(project: Path, value: str) -> None:
    assert duckdb_state(project / "data" / "warehouse.duckdb")[1] == [value]
    assert sqlite_values(project / ".dango" / "auth.db") == [value]
    for rel in _TEXT_FILES:
        assert (project / rel).read_bytes() == f"{value}\n".encode(), rel


def _dango_restore(project: Path, archive: Path) -> str:
    env = {**os.environ, "PYTHONPATH": str(_REPO), "DO_NOT_TRACK": "1", "DANGO_TELEMETRY": "false"}
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    env["RUNTIME__DLTHUB_TELEMETRY"] = "false"
    env.pop("DANGO_PROJECT_ROOT", None)
    proc = subprocess.run(
        [sys.executable, "-m", "dango.cli.main", "backup", "restore", str(archive), "--yes"],
        cwd=project,
        env=env,
        capture_output=True,
        timeout=180,
    )
    output = (proc.stdout + proc.stderr).decode(errors="replace")
    assert proc.returncode == 0 and "Restore complete." in output, output
    return output


def test_the_command_restores_and_its_safety_backup_restores_back(tmp_path: Path) -> None:
    project = tmp_path / "my project"
    _fill(project, "live")
    (project / ".dango" / "project.yml").write_bytes(b"project:\n  name: p\n")
    (project / ".dango" / "sources.yml").write_bytes(b"version: '1.0'\nsources: []\n")
    content = tmp_path / "content"
    _fill(content, "archive")
    archive = tmp_path / "backup-20260101-000000.tar.gz"
    with tarfile.open(archive, mode="w:gz") as tf:
        tf.add(str(content), arcname="backup-20260101-000000")

    _dango_restore(project, archive)
    _assert_holds(project, "archive")

    (safety,) = sorted((project / ".dango" / "backups").glob("pre-restore-*.tar.gz"))
    with tarfile.open(safety) as tf:
        names = tf.getnames()
    assert "dbt/models/staging/deep/stg_orders.sql" in names, names
    assert not [n for n in names if "\\" in n], names
    _dango_restore(project, safety)
    _assert_holds(project, "live")
    assert not list(project.rglob("*.restore-tmp"))
