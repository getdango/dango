"""tests/unit/test_dbt_executable_installed.py

Outside a virtual environment pip puts dbt in a scripts folder that is not beside the interpreter
(Windows ``Scripts``, or the ``--user`` folder) and may not be on PATH. The dbt of the installed
dbt-core package is found through the package's own file list.
"""

from __future__ import annotations

import os
from importlib import metadata
from pathlib import Path, PurePosixPath

import pytest

from dango.transformation import _get_dbt_executable

pytestmark = pytest.mark.unit

DBT_NAME = "dbt.exe" if os.name == "nt" else "dbt"


class _Dist:
    """A dbt-core install whose script was written to ``<root>/user-scripts``."""

    def __init__(self, root: Path, files: list[str] | None) -> None:
        self.root = root
        self.files = None if files is None else [PurePosixPath(f) for f in files]

    def locate_file(self, path: PurePosixPath) -> Path:
        return self.root / "site-packages" / path


def _install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: list[str] | None) -> Path:
    interpreter = tmp_path / "Python312"
    interpreter.mkdir()
    (tmp_path / "site-packages").mkdir()
    scripts = tmp_path / "user-scripts"
    scripts.mkdir()
    (scripts / DBT_NAME).write_text("", encoding="utf-8")
    monkeypatch.setattr("sys.executable", str(interpreter / "python"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    def distribution(name: str) -> _Dist:
        assert name == "dbt-core"
        return _Dist(tmp_path, files)

    monkeypatch.setattr(metadata, "distribution", distribution)
    return scripts / DBT_NAME


def test_finds_the_script_dbt_core_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _install(tmp_path, monkeypatch, ["dbt/__init__.py", f"../user-scripts/{DBT_NAME}"])

    assert Path(_get_dbt_executable()) == script


def test_the_installed_script_wins_over_another_dbt_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _install(tmp_path, monkeypatch, [f"../user-scripts/{DBT_NAME}"])
    monkeypatch.setattr("shutil.which", lambda _name: str(tmp_path / "other" / DBT_NAME))

    assert Path(_get_dbt_executable()) == script


@pytest.mark.parametrize(
    "files", [None, [], ["dbt/__init__.py"], [f"../missing/{DBT_NAME}"], ["dbt/cli/dbt"]]
)
def test_falls_back_to_path_when_the_package_lists_no_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: list[str] | None
) -> None:
    _install(tmp_path, monkeypatch, files)
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/local/bin/dbt")

    assert _get_dbt_executable() == "/usr/local/bin/dbt"


def test_falls_back_when_dbt_core_is_not_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def missing(name: str) -> None:
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr("sys.executable", str(tmp_path / "python"))
    monkeypatch.setattr(metadata, "distribution", missing)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    assert _get_dbt_executable() == "dbt"


def test_this_environments_own_dbt_is_listed_by_dbt_core(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No simulation: with the interpreter's folder out of the way, the real install is found."""
    monkeypatch.setattr("sys.executable", str(tmp_path / "python"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    found = Path(_get_dbt_executable())

    assert found.name == DBT_NAME
    assert found.is_file()
