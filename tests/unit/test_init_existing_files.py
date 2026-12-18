"""tests/unit/test_init_existing_files.py

`dango init` never replaces a file the user already has, and a failed init puts one back.
"""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from dango.cli.init import ProjectInitializer
from dango.cli.init_rollback import take_snapshot

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
USER = b"# the user's own file\r\nkeep me\n"
JAR = "metabase-plugins/duckdb.metabase-driver.jar"
REPLACEABLE = (
    ".dango/sources.yml",
    ".dango/monitors.yml",
    ".pre-commit-config.yaml",
    "docker-compose.yml",
    "Dockerfile.metabase",
    "entrypoint.sh",
    JAR,
    "dbt/dbt_project.yml",
    "dbt/profiles.yml",
    "dbt/macros/get_custom_schema.sql",
)
# Same content on every run, so a byte-identical copy is not a conflict.
FIXED_CONTENT = (
    ".pre-commit-config.yaml",
    "Dockerfile.metabase",
    "entrypoint.sh",
    "dbt/macros/get_custom_schema.sql",
)
# Init adds to these and keeps what is in them (appended rules, kept keys, new schemas/tables).
ADDED_TO = {
    ".gitignore",
    ".dango/auth.yml",
    ".dango/auth.db",
    ".dango/scheduler.db",
    "data/warehouse.duckdb",
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("DANGO_TELEMETRY", "0")
    monkeypatch.setattr("dango.utils.driver.reuse_verified_driver", lambda plugins_dir: True)
    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", lambda self: True)


def _write(root: Path, rel: str, data: bytes = USER) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): None if p.is_dir() else p.read_bytes()
        for p in root.rglob("*")
    }


def _init(project: Path, **kwargs: Any) -> None:
    ProjectInitializer(project).initialize(**{"skip_wizard": True, **kwargs})


def _assert_refused(project: Path, **kwargs: Any) -> None:
    before = _tree(project)
    with pytest.raises(SystemExit) as stopped:
        _init(project, **kwargs)
    assert stopped.value.code == 1
    assert _tree(project) == before


@pytest.mark.parametrize("rel", REPLACEABLE)
def test_init_refuses_before_writing_anything(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    project = tmp_path / "proj"
    _write(project, rel)
    _write(project, "notes.txt")

    _assert_refused(project)

    out = capsys.readouterr().out
    assert rel in out
    assert "Nothing was changed" in out
    assert "--force" not in out


def test_every_conflicting_file_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "proj"
    for rel in REPLACEABLE:
        _write(project, rel)

    _assert_refused(project)

    out = capsys.readouterr().out
    for rel in REPLACEABLE:
        assert rel in out


def test_refusal_comes_before_the_wizard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_questions(self: Any) -> None:
        raise AssertionError("the wizard ran")

    monkeypatch.setattr("dango.cli.wizard.ProjectWizard.run", no_questions)
    project = tmp_path / "proj"
    _write(project, "dbt/dbt_project.yml")

    _assert_refused(project, skip_wizard=False)


def test_force_does_not_replace_files_outside_a_dango_project(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    _write(project, "dbt/dbt_project.yml")

    _assert_refused(project, force=True)


def test_force_still_reinitialises_a_dango_project(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    _init(project)
    _write(project, "entrypoint.sh")

    _init(project, force=True)

    assert (project / "entrypoint.sh").read_bytes() != USER


def test_identical_content_does_not_block_init(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    _init(fresh)
    project = tmp_path / "proj"
    for rel in FIXED_CONTENT:
        _write(project, rel, (fresh / rel).read_bytes())

    _init(project)

    assert (project / ".dango" / "project.yml").is_file()
    for rel in FIXED_CONTENT:
        assert (project / rel).read_bytes() == (fresh / rel).read_bytes(), rel


def test_verified_driver_does_not_block_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dango.utils.driver.verify_driver_jar", lambda path: True)
    project = tmp_path / "proj"
    _write(project, JAR)

    _init(project)

    assert (project / ".dango" / "project.yml").is_file()
    assert (project / JAR).read_bytes() == USER


def test_first_run_in_a_folder_with_other_files(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    others = ("venv/pyvenv.cfg", "README.md", "dbt/models/mine.sql", "data/mine.csv")
    for rel in others:
        _write(project, rel)
    _write(project, ".gitignore", b"node_modules/\n")

    _init(project)

    assert (project / "dbt" / "dbt_project.yml").is_file()
    for rel in others:
        assert (project / rel).read_bytes() == USER, rel
    assert (project / ".gitignore").read_bytes().startswith(b"node_modules/\n")


def test_no_file_written_by_a_fresh_init_replaces_a_user_file(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    _init(fresh)
    written = sorted(
        rel
        for rel, data in _tree(fresh).items()
        if data is not None
        and not rel.startswith(".dango/logs/")
        and rel not in ADDED_TO | {".dango/project.yml"}
    )
    assert {"entrypoint.sh", "dbt/dbt_project.yml", "README.md"} <= set(written)

    replaced = []
    for number, rel in enumerate(written):
        project = tmp_path / f"p{number}"
        _write(project, rel)
        try:
            _init(project)
        except SystemExit:
            pass
        if (project / rel).read_bytes() != USER:
            replaced.append(rel)

    assert replaced == []


def test_link_to_a_missing_file_is_not_written_through(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    target = tmp_path / "elsewhere.sh"
    (project / "entrypoint.sh").symlink_to(target)

    with pytest.raises(SystemExit):
        _init(project)

    assert not target.exists()


def test_cli_init_in_an_existing_dbt_project_changes_nothing(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    files = ("dbt/dbt_project.yml", "dbt/profiles.yml", "docker-compose.yml")
    for rel in files:
        _write(project, rel)
    before = _tree(project)
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONIOENCODING": "cp1252"}

    proc = subprocess.run(
        [sys.executable, "-m", "dango.cli.main", "init"],
        cwd=project,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
    )

    output = (proc.stdout + proc.stderr).decode("cp1252", errors="replace")
    assert proc.returncode == 1, output[-2000:]
    assert "Traceback" not in output
    for rel in files:
        assert rel in output
    assert _tree(project) == before


def test_failed_init_restores_a_differently_capitalised_gitignore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On a disk that ignores case, init appends to this very file; elsewhere it creates its own.
    def boom(self: Any, *args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("stop")

    monkeypatch.setattr(ProjectInitializer, "_setup_auth", boom)
    project = tmp_path / "proj"
    _write(project, ".GITIGNORE", b"node_modules/\n")

    with pytest.raises(RuntimeError):
        _init(project)

    assert _tree(project) == {".GITIGNORE": b"node_modules/\n"}


def test_snapshot_keeps_a_file_listed_under_another_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stands in for a case-ignoring disk on every platform: the listing says `.GITIGNORE`.
    _write(tmp_path, ".gitignore", b"mine\n")
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([self / ".GITIGNORE"]))

    snapshot = take_snapshot(tmp_path)

    assert snapshot.contents[".gitignore"][0] == b"mine\n"
