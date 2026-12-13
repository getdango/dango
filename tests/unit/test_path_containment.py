"""tests/unit/test_path_containment.py

A file source's directory is checked with utils/paths.is_inside: a folder that another thread
creates meanwhile still counts as inside (Windows realpath kept the \\\\?\\ prefix), while ``..``
and links or junctions that leave the project are still refused.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from dango.config.helpers import save_config
from dango.config.models import DataSource
from dango.ingestion.sources.setup_lifecycle import update_source
from dango.ingestion.sources.setup_schema import SourceSetupError
from dango.ingestion.sources.setup_service import create_source
from dango.utils.paths import is_inside

pytestmark = pytest.mark.unit


@pytest.fixture
def project(tmp_path: Path, sample_config: Any) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    sample_config.sources.sources = [
        DataSource(
            name="uploads",
            type="local_files",
            local_files={"directory": "data/uploads/uploads", "file_pattern": "*.csv"},
        )
    ]
    save_config(sample_config, root)
    return root


def _keep_the_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """os.path.realpath as on Windows when another thread creates a missing folder of the path
    between its two lookups: a path that does not exist comes back with the \\\\?\\ prefix."""
    real_realpath = os.path.realpath

    def realpath(path: Any, *, strict: Any = False) -> str:
        result = real_realpath(path, strict=strict)
        if not strict and not os.path.lexists(result):
            return "\\\\?\\" + result
        return result

    monkeypatch.setattr(os.path, "realpath", realpath)


def _link(link: Path, target: Path) -> None:
    """A directory symlink, or a junction on Windows when symlinks need a privilege."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            raise
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


# the source setup checks --------------------------------------------------------------------


def test_create_source_accepts_a_folder_whose_parent_appears_meanwhile(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_the_prefix(monkeypatch)
    result = create_source(project, "local_files", "b0", {"directory": "data/uploads/b0"})
    assert result.source_name == "b0"
    assert (project / "data" / "uploads" / "b0").is_dir()


def test_update_source_accepts_a_folder_whose_parent_appears_meanwhile(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_the_prefix(monkeypatch)
    update_source(project, "uploads", {"directory": "data/other/uploads"})


def test_a_link_out_of_the_project_is_still_refused_by_create_and_update(
    project: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    _link(project / "ext", outside)
    for directory in ("ext", "ext/new", "../outside/new"):
        with pytest.raises(SourceSetupError, match="must be inside the project"):
            create_source(project, "local_files", "evil", {"directory": directory})
        with pytest.raises(SourceSetupError, match="must be inside the project"):
            update_source(project, "uploads", {"directory": directory})
    assert not (outside / "new").exists()


# the helper ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "candidate", ["", ".", "data", "data/uploads/x", "data/./uploads//x", "a/b/c/d"]
)
def test_inside_paths_whether_or_not_they_exist(tmp_path: Path, candidate: str) -> None:
    (tmp_path / "data").mkdir()
    assert is_inside(tmp_path, candidate) is True


@pytest.mark.parametrize(
    "candidate",
    ["..", "../outside", "data/../../outside", "new/../..", "new/x/../../..", "data/new/../../.."],
)
def test_dot_dot_out_of_the_root_is_refused(tmp_path: Path, candidate: str) -> None:
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    assert is_inside(root, candidate) is False


def test_absolute_paths(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    assert is_inside(root, root / "data" / "new") is True
    assert is_inside(root, tmp_path / "elsewhere") is False


def test_a_link_or_junction_leaving_the_root_is_refused(tmp_path: Path) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    _link(root / "ext", outside)
    assert is_inside(root, "ext") is False
    assert is_inside(root, "ext/new") is False
    assert is_inside(root, "ext/new/deeper") is False


def test_a_link_to_a_folder_inside_the_root_is_followed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "real").mkdir(parents=True)
    _link(root / "alias", root / "real")
    assert is_inside(root, "alias/new") is True


def test_a_dangling_link_is_refused_not_taken_as_missing(tmp_path: Path) -> None:
    root, gone = tmp_path / "root", tmp_path / "gone"
    root.mkdir()
    gone.mkdir()
    _link(root / "ext", gone)
    shutil.rmtree(gone)
    assert is_inside(root, "ext/new") is False


def test_a_root_that_does_not_exist_contains_nothing(tmp_path: Path) -> None:
    assert is_inside(tmp_path / "missing", "x") is False


def test_the_helper_never_depends_on_a_non_strict_realpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _keep_the_prefix(monkeypatch)
    assert is_inside(tmp_path, "data/uploads/b0") is True
