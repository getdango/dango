"""tests/unit/test_init_force.py

`dango init --force` keeps the project's configuration and saves a copy of what it replaces.
"""

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from dango.cli.init import ProjectInitializer

pytestmark = pytest.mark.unit

MARK = b"\n# MY EDIT\n"
SOURCES = (
    b"# my sources\r\nversion: '1.0'\nsources:\n- name: orders\n  type: csv\n  enabled: true\n"
    b"  csv:\n    directory: data/uploads\n    file_pattern: '*.csv'\n"
)
MONITORS = b"# my monitors\nenabled: false\nmonitors: []\n"
REPLACED = (
    ".pre-commit-config.yaml",
    "docker-compose.yml",
    "Dockerfile.metabase",
    "entrypoint.sh",
    "dbt/dbt_project.yml",
    "dbt/profiles.yml",
    "dbt/macros/get_custom_schema.sql",
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("DANGO_TELEMETRY", "0")
    monkeypatch.setattr("dango.utils.driver.reuse_verified_driver", lambda plugins_dir: True)
    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", lambda self: True)


def _init(project: Path, **kwargs: Any) -> None:
    ProjectInitializer(project).initialize(**{"skip_wizard": True, **kwargs})


def _append(project: Path, rel: str, data: bytes = MARK) -> bytes:
    path = project / rel
    path.write_bytes(path.read_bytes() + data)
    return path.read_bytes()


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): None if p.is_dir() else p.read_bytes()
        for p in root.rglob("*")
        if not p.relative_to(root).as_posix().startswith(".dango/logs")
    }


def _unwrapped(capsys: pytest.CaptureFixture[str]) -> str:
    """Console output without whitespace: the terminal width may wrap even inside a name."""
    return "".join(capsys.readouterr().out.split())


def _copies(project: Path) -> list[Path]:
    return sorted((project / ".dango" / "backups").glob("init-force-*"))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """An initialised project with the user's own configuration and edits."""
    root = tmp_path / "proj"
    _init(root)
    project_yml = root / ".dango" / "project.yml"
    data = yaml.safe_load(project_yml.read_text(encoding="utf-8"))
    data["project"]["name"] = "My Shop"
    data["project"]["purpose"] = "My own purpose"
    data["platform"]["port"] = 18899
    data["platform"]["metabase_port"] = 13999
    project_yml.write_bytes(b"# my notes\n" + yaml.safe_dump(data, sort_keys=False).encode("utf-8"))
    (root / ".dango" / "sources.yml").write_bytes(SOURCES)
    (root / ".dango" / "monitors.yml").write_bytes(MONITORS)
    return root


@pytest.mark.parametrize("rel", [".dango/project.yml", ".dango/sources.yml", ".dango/monitors.yml"])
def test_force_keeps_configuration(project: Path, rel: str) -> None:
    before = (project / rel).read_bytes()

    _init(project, force=True)

    assert (project / rel).read_bytes() == before


def test_force_renders_compose_from_the_kept_project(project: Path) -> None:
    project_id = yaml.safe_load((project / ".dango" / "project.yml").read_bytes())["project"]["id"]

    _init(project, force=True)

    compose = (project / "docker-compose.yml").read_text(encoding="utf-8")
    assert "13999:3000" in compose
    assert project_id in compose
    assert "my_shop" in (project / "dbt" / "dbt_project.yml").read_text(encoding="utf-8")


def test_force_copies_every_file_it_replaces(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    edited = {rel: _append(project, rel) for rel in REPLACED}
    capsys.readouterr()

    _init(project, force=True)

    [copy] = _copies(project)
    for rel, data in edited.items():
        assert (copy / rel).read_bytes() == data, rel
        assert (project / rel).read_bytes() != data, rel
    out = _unwrapped(capsys)
    assert copy.name in out
    for rel in REPLACED:
        assert rel in out


def test_unchanged_packaged_files_and_the_driver_are_not_copied(project: Path) -> None:
    jar = project / "metabase-plugins" / "duckdb.metabase-driver.jar"
    jar.parent.mkdir(exist_ok=True)
    jar.write_bytes(b"an older driver")

    _init(project, force=True)

    [copy] = _copies(project)
    assert not (copy / "metabase-plugins").exists()
    assert (copy / ".dango" / "auth.yml").is_file()
    assert not (copy / "entrypoint.sh").exists()
    assert (copy / "dbt" / "dbt_project.yml").is_file()


def test_a_second_force_does_not_overwrite_the_first_copy(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SameSecond(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "SameSecond":
            return cls(2026, 1, 2, 3, 4, 5, tzinfo=tz)

    monkeypatch.setattr("dango.cli.init_force.datetime", SameSecond)
    first = _append(project, "dbt/dbt_project.yml")
    _init(project, force=True)
    second = _append(project, "dbt/dbt_project.yml", b"# SECOND EDIT\n")

    _init(project, force=True)

    saved = {(copy / "dbt" / "dbt_project.yml").read_bytes() for copy in _copies(project)}
    assert saved == {first, second}


def test_project_yml_that_has_to_change_is_copied_first(project: Path) -> None:
    project_yml = project / ".dango" / "project.yml"
    project_yml.write_bytes(project_yml.read_bytes().replace(b"enabled: true", b"enabled: false"))
    before = project_yml.read_bytes()
    assert b"enabled: false" in before

    _init(project, force=True)

    [copy] = _copies(project)
    assert (copy / ".dango" / "project.yml").read_bytes() == before
    data = yaml.safe_load(project_yml.read_bytes())
    assert data["auth"]["enabled"] is True
    assert data["platform"]["port"] == 18899


@pytest.mark.parametrize("rel", [".dango/project.yml", ".dango/sources.yml"])
def test_force_refuses_unreadable_configuration(
    project: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    (project / rel).write_bytes(b"project: [unclosed\n")
    before = _tree(project)

    with pytest.raises(SystemExit) as stopped:
        _init(project, force=True)

    assert stopped.value.code == 1
    assert _tree(project) == before
    out = _unwrapped(capsys)
    assert Path(rel).name in out
    assert "Nothingwaschanged" in out


def test_force_changes_nothing_when_a_copy_cannot_be_saved(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    edited = {rel: _append(project, rel) for rel in REPLACED}

    def full_disk(*args: Any, **kwargs: Any) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(shutil, "copy2", full_disk)

    with pytest.raises(SystemExit) as stopped:
        _init(project, force=True)

    assert stopped.value.code == 1
    for rel, data in edited.items():
        assert (project / rel).read_bytes() == data, rel
    assert (project / ".dango" / "sources.yml").read_bytes() == SOURCES
    assert "Nospaceleftondevice" in _unwrapped(capsys)


def test_copies_survive_a_failed_force(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    edited = _append(project, "dbt/dbt_project.yml")
    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", lambda self: False)

    with pytest.raises(SystemExit):
        _init(project, force=True)

    [copy] = _copies(project)
    assert (copy / "dbt" / "dbt_project.yml").read_bytes() == edited
    assert (project / ".dango" / "sources.yml").read_bytes() == SOURCES


def test_force_does_not_ask_the_setup_questions(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_questions(self: Any) -> None:
        raise AssertionError("the wizard ran")

    monkeypatch.setattr("dango.cli.wizard.ProjectWizard.run", no_questions)
    monkeypatch.setattr(ProjectInitializer, "_prompt_telemetry_consent", lambda self, c: None)

    _init(project, force=True, skip_wizard=False)

    assert (project / ".dango" / "sources.yml").read_bytes() == SOURCES


def test_force_recreates_missing_configuration_files(project: Path) -> None:
    stripe = (
        b"version: '1.0'\nsources:\n- name: payments\n  type: stripe\n  enabled: true\n"
        b"  stripe:\n    stripe_secret_key_env: STRIPE_API_KEY\n"
    )
    (project / ".dango" / "sources.yml").write_bytes(stripe)
    (project / ".dango" / "monitors.yml").unlink()
    _init(project, force=True)
    generated = yaml.safe_load((project / ".dango" / "monitors.yml").read_bytes())
    assert "payments" in str(generated["monitors"])

    (project / ".dango" / "sources.yml").unlink()
    _init(project, force=True)
    assert yaml.safe_load((project / ".dango" / "sources.yml").read_bytes())["sources"] == []


def test_plain_init_says_what_force_does(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _tree(project)
    capsys.readouterr()

    with pytest.raises(SystemExit) as stopped:
        _init(project)

    assert stopped.value.code == 1
    assert _tree(project) == before
    out = _unwrapped(capsys)
    assert "Nothingwaschanged" in out
    assert "--force" in out
    assert "sources.yml" in out
    assert "replaces" in out
    assert ".dango/backups/" in out


# Written by "someone else" while a --force run is going; the last two are folders the run may add.
OTHERS = (
    "data/uploads/orders_new.csv",
    "data/warehouse.duckdb.wal",
    "dbt/models/staging/stg_orders.sql",
    ".dango/state/sync_history.json",
    "custom_sources/mine.py",
)
CONFIG_AND_DBT = (
    ".dango/project.yml",
    ".dango/auth.yml",
    ".gitignore",
    "docker-compose.yml",
    "entrypoint.sh",
    "dbt/dbt_project.yml",
    "dbt/profiles.yml",
    "dbt/macros/get_custom_schema.sql",
)


def _write_others(project: Path) -> None:
    for rel in OTHERS:
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_bytes(b"written during the run\n")


@pytest.mark.parametrize("failure", ["docs", "error", "interrupt"])
def test_failed_force_puts_files_back_and_deletes_nothing_in_folders(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    for rel in ("dbt/dbt_project.yml", "dbt/profiles.yml", "dbt/macros/get_custom_schema.sql"):
        _append(project, rel)
    # Login off, so the auth step rewrites project.yml and auth.yml before the failure
    for rel in (".dango/project.yml", ".dango/auth.yml"):
        path = project / rel
        path.write_bytes(path.read_bytes().replace(b"enabled: true", b"enabled: false"))
    shutil.rmtree(project / "custom_sources")
    before = {rel: (project / rel).read_bytes() for rel in CONFIG_AND_DBT}
    real_auth = ProjectInitializer._setup_auth

    def docs(self: Any) -> bool:
        _write_others(project)
        return failure != "docs"

    def auth_then_stop(self: Any, **kwargs: Any) -> bool:
        real_auth(self, **kwargs)
        assert (project / ".dango" / "project.yml").read_bytes() != before[".dango/project.yml"]
        raise RuntimeError("stop") if failure == "error" else KeyboardInterrupt()

    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", docs)
    monkeypatch.setattr(ProjectInitializer, "_setup_auth", auth_then_stop)
    capsys.readouterr()

    with pytest.raises(RuntimeError if failure == "error" else SystemExit):
        _init(project, force=True)

    for rel in OTHERS:
        assert (project / rel).is_file(), rel
    for rel, data in before.items():
        assert (project / rel).read_bytes() == data, rel
    [copy] = _copies(project)
    out = _unwrapped(capsys)
    assert f"Copiesofthepreviousfiles:.dango/backups/{copy.name}" in out
    assert "dangoinit--force" in out
    if failure == "docs":
        assert "Retry:dangoinit--force" in out


def test_a_file_that_cannot_be_put_back_is_named_and_the_rest_are_restored(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    edited = {rel: _append(project, rel) for rel in ("dbt/dbt_project.yml", "dbt/profiles.yml")}
    real_copy = shutil.copy2

    def refuse_dbt_project(source: Any, target: Any, **kwargs: Any) -> Any:
        if Path(target) == project / "dbt" / "dbt_project.yml":
            raise OSError("read-only")
        return real_copy(source, target, **kwargs)

    def docs(self: Any) -> bool:
        monkeypatch.setattr(shutil, "copy2", refuse_dbt_project)
        return False

    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", docs)
    capsys.readouterr()

    with pytest.raises(SystemExit):
        _init(project, force=True)

    assert (project / "dbt" / "profiles.yml").read_bytes() == edited["dbt/profiles.yml"]
    assert "Couldnotrestoredbt/dbt_project.yml" in _unwrapped(capsys)


def _fail_after_edits(
    project: Path, monkeypatch: pytest.MonkeyPatch, rels: tuple[str, ...]
) -> dict[str, bytes]:
    """Make the next --force fail after someone else edits `rels`; return what they wrote."""
    written: dict[str, bytes] = {}

    def docs(self: Any) -> bool:
        for rel in rels:
            written[rel] = _append(project, rel, b"# edited during the run\n")
        return False

    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", docs)
    return written


def test_a_file_edited_during_a_failed_force_is_kept_before_it_is_put_back(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rels = (".dango/project.yml", "dbt/dbt_project.yml")
    before = {rel: (project / rel).read_bytes() for rel in rels}
    written = _fail_after_edits(project, monkeypatch, rels)
    capsys.readouterr()

    with pytest.raises(SystemExit):
        _init(project, force=True)

    [copy] = _copies(project)
    for rel in rels:
        assert (project / rel).read_bytes() == before[rel], rel
        assert (copy / "live-at-failure" / rel).read_bytes() == written[rel], rel
    # Only files that differed from their copy are set aside
    assert not (copy / "live-at-failure" / ".dango" / "auth.yml").exists()
    assert f".dango/backups/{copy.name}/live-at-failure" in _unwrapped(capsys)


def test_a_live_file_that_cannot_be_set_aside_is_not_overwritten(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rels = (".dango/project.yml", "dbt/dbt_project.yml")
    before = (project / "dbt" / "dbt_project.yml").read_bytes()
    written = _fail_after_edits(project, monkeypatch, rels)
    real_copy = shutil.copy2

    def no_room(source: Any, target: Any, **kwargs: Any) -> Any:
        if Path(target).as_posix().endswith("live-at-failure/.dango/project.yml"):
            raise OSError("no room")
        return real_copy(source, target, **kwargs)

    monkeypatch.setattr(shutil, "copy2", no_room)
    capsys.readouterr()

    with pytest.raises(SystemExit):
        _init(project, force=True)

    assert (project / ".dango" / "project.yml").read_bytes() == written[".dango/project.yml"]
    assert (project / "dbt" / "dbt_project.yml").read_bytes() == before
    assert "Couldnotrestore.dango/project.yml" in _unwrapped(capsys)


def test_failed_force_deletes_nothing_in_folders_even_without_a_copy_folder(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("dango.cli.init.save_copies", lambda project_dir: None)

    def docs(self: Any) -> bool:
        _write_others(project)
        return False

    monkeypatch.setattr(ProjectInitializer, "_generate_dbt_docs", docs)
    shutil.rmtree(project / "custom_sources")

    with pytest.raises(SystemExit):
        _init(project, force=True)

    for rel in OTHERS:
        assert (project / rel).is_file(), rel


def test_nothing_is_set_aside_when_the_run_fails_before_writing(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def stop(self: Any) -> None:
        raise RuntimeError("stop")

    monkeypatch.setattr(ProjectInitializer, "_create_directory_structure", stop)
    capsys.readouterr()

    with pytest.raises(RuntimeError):
        _init(project, force=True)

    [copy] = _copies(project)
    assert not (copy / "live-at-failure").exists()
    assert "live-at-failure" not in _unwrapped(capsys)
