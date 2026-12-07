"""tests/unit/test_temp_files_ignored_by_git.py

A temporary file that a hard kill leaves next to a secret file (.env, .dango/metabase.yml, .dlt/secrets.toml) is ignored by git, both in a fresh `dango init` project and after `dango start`.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dango.cli.init import ProjectInitializer
from dango.config.credentials import ensure_sensitive_artifact_gitignores
from dango.utils.atomic_files import write_text_atomic
from dango.utils.private_files import write_private_text

pytestmark = pytest.mark.unit

_SECRET_FILES: list[tuple[str, Callable[[Path, str], None]]] = [
    (".env", write_text_atomic),
    (".dango/metabase.yml", write_text_atomic),
    (".dlt/secrets.toml", write_private_text),
]


def _fresh_init(root: Path) -> None:
    ProjectInitializer(root)._create_gitignore()


def _start_only(root: Path) -> None:
    ensure_sensitive_artifact_gitignores(root)


def _temporary_name(
    root: Path, rel: str, writer: Callable[[Path, str], None], monkeypatch: pytest.MonkeyPatch
) -> str:
    """The name of the temporary file a real save of *rel* uses (the one a kill would leave)."""
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    sources: list[Path] = []
    real_replace = os.replace

    def recording_replace(src: Any, dst: Any) -> None:
        sources.append(Path(src))
        real_replace(src, dst)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", recording_replace)
        writer(target, "SECRET=1\n")
    [temporary] = sources
    return temporary.relative_to(root).as_posix()


@pytest.mark.parametrize("setup", [_fresh_init, _start_only], ids=["dango-init", "dango-start"])
@pytest.mark.parametrize(("rel", "writer"), _SECRET_FILES, ids=[rel for rel, _ in _SECRET_FILES])
def test_a_left_over_temporary_file_is_ignored_by_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Path], None],
    rel: str,
    writer: Callable[[Path, str], None],
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    setup(tmp_path)
    temporary = _temporary_name(tmp_path, rel, writer, monkeypatch)

    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "--no-index", temporary], cwd=tmp_path, check=False
    )

    assert ignored.returncode == 0, f"{temporary} is not ignored by git"
