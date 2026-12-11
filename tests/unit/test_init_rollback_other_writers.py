"""tests/unit/test_init_rollback_other_writers.py

A failed first `dango init` removes only the paths that run wrote. A file another program saved
while init ran stays, in folders that existed before and in folders init made (A02).
"""

from pathlib import Path
from typing import Any

import pytest

from dango.cli.init import ProjectInitializer

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("DANGO_TELEMETRY", "0")
    monkeypatch.setattr("dango.utils.driver.reuse_verified_driver", lambda plugins_dir: True)
    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", lambda self: True)


def _tree(project: Path) -> set[str]:
    return {p.relative_to(project).as_posix() for p in project.rglob("*")}


def _around(monkeypatch: pytest.MonkeyPatch, step: str, before: Any = None, after: Any = None):
    """Run `before(project_dir)`, the real init step, `after(project_dir)`, then fail."""
    real = getattr(ProjectInitializer, step)

    def wrapper(self: ProjectInitializer, *args: Any, **kwargs: Any) -> Any:
        if before:
            before(self.project_dir)
        real(self, *args, **kwargs)
        if after:
            after(self.project_dir)
        raise RuntimeError("stop")

    monkeypatch.setattr(ProjectInitializer, step, wrapper)


def test_files_saved_meanwhile_in_existing_data_and_dbt_folders_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    (project / "data").mkdir(parents=True)
    (project / "dbt" / "models").mkdir(parents=True)
    (project / "data" / "before.csv").write_bytes(b"a\n1\n")

    def other_program(root: Path) -> None:
        (root / "data" / "export.csv").write_bytes(b"id\n7\n")
        (root / "data" / "uploads" / "dropped.csv").write_bytes(b"x\n")
        (root / "dbt" / "models" / "mine.sql").write_bytes(b"select 1\n")
        (root / "dbt" / "models" / "marts" / "kpi.sql").write_bytes(b"select 2\n")

    _around(monkeypatch, "_create_dbt_project", after=other_program)

    with pytest.raises(RuntimeError):
        ProjectInitializer(project).initialize(skip_wizard=True)

    assert (project / "data" / "before.csv").read_bytes() == b"a\n1\n"
    assert (project / "data" / "export.csv").read_bytes() == b"id\n7\n"
    assert (project / "data" / "uploads" / "dropped.csv").read_bytes() == b"x\n"
    assert (project / "dbt" / "models" / "mine.sql").read_bytes() == b"select 1\n"
    assert (project / "dbt" / "models" / "marts" / "kpi.sql").read_bytes() == b"select 2\n"
    # init's own files and the folders it made that are empty again are gone
    assert _tree(project) == {
        "data",
        "data/before.csv",
        "data/export.csv",
        "data/uploads",
        "data/uploads/dropped.csv",
        "dbt",
        "dbt/models",
        "dbt/models/mine.sql",
        "dbt/models/marts",
        "dbt/models/marts/kpi.sql",
    }


def test_file_saved_meanwhile_in_a_folder_init_made_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()

    def other_program(root: Path) -> None:
        (root / "data" / "user_upload.csv").write_bytes(b"a,b\n")
        (root / "custom_sources" / "my_source.py").write_bytes(b"# mine\n")

    _around(monkeypatch, "_create_readme", after=other_program)

    with pytest.raises(RuntimeError):
        ProjectInitializer(project).initialize(skip_wizard=True)

    assert _tree(project) == {
        "data",
        "data/user_upload.csv",
        "custom_sources",
        "custom_sources/my_source.py",
    }


@pytest.mark.parametrize(
    ("step", "rel"),
    [
        ("_create_readme", "README.md"),
        ("_create_claude_md", "CLAUDE.md"),
        ("_create_claude_md", "AGENTS.md"),
        ("_create_compatibility_md", "COMPATIBILITY.md"),
        ("_create_scalability_md", "SCALABILITY.md"),
        ("_create_marts_readme", "dbt/models/marts/README.md"),
        ("_create_custom_sources_init", "custom_sources/__init__.py"),
        ("_create_custom_sources_readme", "custom_sources/README.md"),
    ],
)
def test_file_another_program_created_under_an_init_name_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, rel: str
) -> None:
    """Init writes these only when missing; one that appeared during the run is not init's."""
    project = tmp_path / "proj"
    project.mkdir()

    def other_program(root: Path) -> None:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"theirs\n")

    _around(monkeypatch, step, before=other_program)

    with pytest.raises(RuntimeError):
        ProjectInitializer(project).initialize(skip_wizard=True)

    assert (project / rel).read_bytes() == b"theirs\n"


def test_gitignore_created_meanwhile_is_kept_and_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()

    def other_program(root: Path) -> None:
        (root / ".gitignore").write_bytes(b"node_modules/\n")

    _around(monkeypatch, "_create_directory_structure", before=other_program)

    with pytest.raises(RuntimeError):
        ProjectInitializer(project).initialize(skip_wizard=True)

    # init added its rules to the other program's file; the file stays
    assert (project / ".gitignore").read_bytes().startswith(b"node_modules/\n")


def test_rollback_reports_what_it_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "proj"
    (project / "data").mkdir(parents=True)

    def other_program(root: Path) -> None:
        (root / "data" / "export.csv").write_bytes(b"id\n")

    _around(monkeypatch, "_create_readme", after=other_program)

    with pytest.raises(RuntimeError):
        ProjectInitializer(project).initialize(skip_wizard=True)

    out = " ".join(capsys.readouterr().out.split())
    assert "Kept data/export.csv" in out


def test_everything_a_failed_init_wrote_is_recognised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auth, the databases and dbt's output folders: a failure after them leaves nothing."""
    project = tmp_path / "proj"
    project.mkdir()

    def fake_docs(self: ProjectInitializer) -> bool:
        # as `dbt docs generate --profiles-dir dbt` writes; `.user.yml` is dbt's tracking cookie,
        # written into the profiles folder when anonymous usage stats are on (the default)
        written = (
            "dbt/target/index.html",
            "dbt/target/manifest.json",
            "dbt/logs/dbt.log",
            "dbt/.user.yml",
        )
        for rel in written:
            path = self.project_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8")
        return True

    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", fake_docs)
    _around(monkeypatch, "_setup_auth")

    with pytest.raises(RuntimeError):
        ProjectInitializer(project).initialize(skip_wizard=True)

    assert _tree(project) == set()


def test_gitignore_rules_are_not_written_through_a_dangling_link(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    target = tmp_path / "elsewhere"
    (project / ".gitignore").symlink_to(target)

    ProjectInitializer(project)._create_gitignore()

    assert not target.exists()
    assert (project / ".gitignore").is_symlink()


def test_a_folder_removed_whole_is_reported_on_one_line(tmp_path: Path) -> None:
    """dbt's output (dozens of files) is reported as the one folder init made, as before."""
    from dango.cli.init_rollback import rollback_to_snapshot, take_snapshot

    project = tmp_path / "proj"
    project.mkdir()
    snapshot = take_snapshot(project)
    for rel in ("dbt/target/compiled/a.sql", "dbt/target/manifest.json", "dbt/logs/dbt.log"):
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_text("x", encoding="utf-8")
    (project / "dbt" / "dbt_project.yml").write_text("name: p\n", encoding="utf-8")

    lines = rollback_to_snapshot(project, snapshot)

    assert lines == ["Removed dbt"]
    assert not (project / "dbt").exists()
