"""tests/unit/test_clone_profiles.py

A git clone of a Dango project has no dbt/profiles.yml (Dango's .gitignore lists it): sync, run and every dbt caller recreate it exactly as `dango init` writes it, and never over a file.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import socket
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import duckdb
import pytest
import yaml
from click.testing import CliRunner

from dango.cli.init import ProjectInitializer
from dango.cli.main import cli
from dango.cli.validate import ProjectValidator

pytestmark = pytest.mark.unit

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
PROFILES = Path("dbt") / "profiles.yml"
DBT_PROJECT = Path("dbt") / "dbt_project.yml"
RAW_TOOL_TEXT = ("Traceback", "Could not find profile", "Runtime Error", "No dbt_project.yml")
_GIT = shutil.which("git")


def _git(cwd: Path, *args: str) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    assert _GIT is not None
    subprocess.run(
        [_GIT, "-c", "core.autocrlf=false", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
    )


def _init(root: Path, home: Path) -> None:
    """The real `dango init --skip-wizard`, without the driver download and dbt docs."""
    patcher = pytest.MonkeyPatch()
    patcher.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    patcher.setenv("HOME", str(home))
    patcher.setenv("USERPROFILE", str(home))
    patcher.setenv("DANGO_TELEMETRY", "0")
    patcher.setattr("dango.utils.driver.reuse_verified_driver", lambda plugins_dir: True)
    patcher.setattr(ProjectInitializer, "_generate_dbt_docs", lambda self: True)
    try:
        ProjectInitializer(root).initialize(skip_wizard=True)
    finally:
        patcher.undo()


@pytest.fixture(scope="module")
def origin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A project made by `dango init`, with one CSV source, committed to git."""
    if _GIT is None:
        pytest.skip("git is not installed")
    home = tmp_path_factory.mktemp("home")
    root = tmp_path_factory.mktemp("origin") / "shop"
    _init(root, home)
    (root / ".dango" / "sources.yml").write_text(
        "version: '1.0'\nsources:\n  - name: sales\n    type: csv\n    csv:\n"
        "      directory: inputs\n",
        encoding="utf-8",
    )
    (root / "inputs").mkdir()
    (root / "inputs" / "sales.csv").write_text("id,amount\n1,10\n2,20\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "project")
    return root


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "home").mkdir()  # DuckDB (so dbt) fails when HOME names a missing directory
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("DANGO_TELEMETRY", "0")
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)


@pytest.fixture
def clone(origin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fresh `git clone` of the project, as the current directory."""
    root = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(root))
    monkeypatch.chdir(root)
    return root


def _invoke(argv: list[str]) -> tuple[int, str]:
    with patch(
        "dango.visualization.metabase.refresh_metabase_connection",
        return_value=(False, None, None),
    ):
        result = CliRunner().invoke(cli, argv)
    return result.exit_code, _ANSI.sub("", result.output)


def _tree(root: Path) -> dict[str, bytes | None]:
    found: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith((".git/", ".dango/logs")):
            continue
        found[rel] = None if path.is_dir() or path.is_symlink() else path.read_bytes()
    return found


def _tables(root: Path) -> set[str]:
    with duckdb.connect(str(root / "data" / "warehouse.duckdb"), read_only=True) as con:
        rows = con.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables"
        )
        return {r[0] for r in rows.fetchall()}


# --- the clone itself ------------------------------------------------------------------


def test_a_clone_has_no_profiles_yml_and_the_check_says_it_is_regenerable(clone: Path) -> None:
    from dango.cli.scaffold import check_scaffold

    assert (clone / DBT_PROJECT).is_file()
    assert not (clone / PROFILES).exists()  # positive control: the trap is really there
    for command in ("sync", "run", "validate"):
        missing = {p.item.path: p for p in check_scaffold(clone, command).missing}
        problem = missing["dbt/profiles.yml"]
        assert problem.regenerable
        assert "version control or a backup" not in problem.message
        assert "dango sync" in problem.message and "dango run" in problem.message


def test_nothing_dango_init_gitignores_is_required_to_exist(origin: Path) -> None:
    """A clone lacks every gitignored path, so the scaffold check must be able to recreate it."""
    from dango.cli import scaffold

    assert _GIT is not None
    for item in scaffold.SCAFFOLD_ITEMS:
        ignored = (
            subprocess.run(
                [_GIT, "check-ignore", "-q", item.path], cwd=origin, capture_output=True
            ).returncode
            == 0
        )
        if ignored:
            assert item.action in (scaffold.AUTO, scaffold.GENERATE, scaffold.RENDER), item


# --- dango start / sync / run on a clone -----------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_start_on_a_clone_reaches_docker_and_points_to_sync(clone: Path) -> None:
    """`dango start` never needed profiles.yml; it still says to run `dango sync` first."""
    project_yml = clone / ".dango" / "project.yml"
    data = yaml.safe_load(project_yml.read_text(encoding="utf-8"))
    data["platform"] = {
        "port": _free_port(),
        "metabase_port": _free_port(),
        "dbt_docs_port": _free_port(),
        "marimo_port": _free_port(),
    }
    project_yml.write_text(yaml.safe_dump(data), encoding="utf-8")
    services = MagicMock(side_effect=RuntimeError("services stopped by the test"))

    def no_docker(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError("docker is not run by these tests")

    with (
        patch("dango.platform.common.startup.start_docker_services", services),
        patch("dango.platform.common.startup.ensure_duckdb_driver", MagicMock()),
        patch("subprocess.run", no_docker),
    ):
        _, output = _invoke(["start"])
    assert services.call_count == 1, output
    assert "missing files" not in output
    assert "looks like a cloned project" in output


def test_sync_on_a_clone_loads_and_transforms(origin: Path, clone: Path) -> None:
    code, output = _invoke(["sync", "--yes"])
    assert code == 0, output
    for text in RAW_TOOL_TEXT:
        assert text not in output, output
    assert (clone / PROFILES).read_bytes() == (origin / PROFILES).read_bytes()
    tables = _tables(clone)
    assert any(t.endswith(".sales") and t.startswith("raw") for t in tables), tables
    assert any(t.startswith("staging.stg_sales") for t in tables), (
        tables
    )  # dbt ran with the recreated profile


def test_run_on_a_clone_builds(origin: Path, clone: Path) -> None:
    code, output = _invoke(["run"])
    assert code == 0, output
    for text in RAW_TOOL_TEXT:
        assert text not in output, output
    assert (clone / PROFILES).read_bytes() == (origin / PROFILES).read_bytes()


def test_sync_never_replaces_an_existing_profiles_yml(clone: Path) -> None:
    mine = "# my own profile, not a valid one\n"
    (clone / PROFILES).write_text(mine, encoding="utf-8")
    from dango.cli.scaffold import check_scaffold

    assert all(p.item.path != "dbt/profiles.yml" for p in check_scaffold(clone, "sync").missing)
    _invoke(["sync", "--yes"])  # dbt fails on this profile; the file is what matters
    assert (clone / PROFILES).read_text(encoding="utf-8") == mine


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
def test_a_dangling_link_at_profiles_yml_is_reported_and_left_alone(clone: Path) -> None:
    link = clone / PROFILES
    link.symlink_to(clone / "elsewhere.yml")
    before = _tree(clone)
    code, output = _invoke(["sync", "--yes"])
    assert code == 1, output
    assert "dbt/profiles.yml" in output and "link" in output
    assert link.is_symlink() and not (clone / "elsewhere.yml").exists()
    assert _tree(clone) == before


_HOSTILE_DBT_PROJECTS = {
    "garbage": b"name: [unclosed\n  profile: x: y\n",
    "jinja-profile": b"name: shop\nprofile: \"{{ env_var('P') }}\"\n",
    "no-profile": b"name: shop\nversion: '1.0.0'\n",
    "a-list": b"- profile: shop\n",
    "not-utf8": b"name: shop\nprofile: '\xff\xfe'\n",
    "quote-in-name": b'name: shop\nprofile: "a: b\\n"\n',
    "trailing-newline": b'name: shop\nprofile: "shop\\n"\n',
    "empty": b"",
}


@pytest.mark.parametrize("kind", sorted(_HOSTILE_DBT_PROJECTS))
def test_sync_on_a_clone_with_an_unusable_dbt_project_says_why_and_writes_nothing(
    clone: Path, kind: str
) -> None:
    (clone / DBT_PROJECT).write_bytes(_HOSTILE_DBT_PROJECTS[kind])
    before = _tree(clone)
    code, output = _invoke(["sync", "--yes"])
    assert code == 1, output
    assert "missing files that 'dango sync' needs" in output  # stopped before any write
    assert "dbt/profiles.yml" in output and "dbt/dbt_project.yml" in output
    assert "Restore it from version control" not in output
    for text in RAW_TOOL_TEXT:
        assert text not in output, output
    assert _tree(clone) == before


def test_sync_on_a_clone_without_dbt_project_writes_nothing(clone: Path) -> None:
    (clone / DBT_PROJECT).unlink()
    shutil.rmtree(clone / ".dlt")
    before = _tree(clone)
    code, output = _invoke(["sync", "--yes"])
    assert code == 1, output
    assert "dbt/dbt_project.yml: missing" in output
    assert "dbt/profiles.yml: missing" in output and "missing too" in output
    assert _tree(clone) == before
    assert not (clone / "data").exists()


def test_a_read_only_dbt_folder_is_a_clean_failure(clone: Path) -> None:
    from dango.transformation import dbt_profile

    def deny(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError(errno.EACCES, "Permission denied")

    with patch.object(dbt_profile, "_create_new", deny):
        code, output = _invoke(["run"])
    assert code == 1, output
    assert "dbt/profiles.yml" in output and "Permission denied" in output
    assert "Traceback" not in output
    assert not (clone / PROFILES).exists()


# --- the other dbt callers: scheduler, web upload, MCP, model service, docs ----------


def test_run_dbt_models_on_a_clone_recreates_the_profile(origin: Path, clone: Path) -> None:
    """The scheduler, the web upload route and MCP all call run_dbt_models."""
    from dango.transformation import run_dbt_models

    ok, output = run_dbt_models(clone)
    assert ok, output
    assert (clone / PROFILES).read_bytes() == (origin / PROFILES).read_bytes()


def test_scheduler_coalesced_dbt_on_a_clone(origin: Path, clone: Path) -> None:
    from dango.platform.scheduling import jobs

    with (
        patch(
            "dango.platform.common.metabase_lifecycle.stop_metabase_for_writes",
            return_value=False,
        ),
        patch("dango.platform.common.metabase_lifecycle.start_metabase_after_writes"),
    ):
        ok, output = jobs._run_dbt_under_lock(clone, "*")
    assert ok, output
    assert (clone / PROFILES).read_bytes() == (origin / PROFILES).read_bytes()


def test_model_service_parse_and_docs_on_a_clone(origin: Path, clone: Path) -> None:
    from dango.transformation import generate_dbt_docs
    from dango.transformation.model_service import parse_project

    ok, output = parse_project(clone)  # 30 s limit: may time out on a loaded test machine
    assert ok or "timed out" in output, output
    assert (clone / PROFILES).read_bytes() == (origin / PROFILES).read_bytes()
    (clone / PROFILES).unlink()
    ok, output = generate_dbt_docs(clone)
    assert ok, output
    assert (clone / PROFILES).is_file()


def test_web_model_run_and_file_watcher_on_a_clone(origin: Path, clone: Path) -> None:
    import asyncio

    import dango.web.routes.dbt as web_dbt
    from dango.platform.local import watcher_runner

    with patch.object(web_dbt, "get_project_root", return_value=clone):
        with patch.object(web_dbt.ws_manager, "broadcast", AsyncMock()):
            asyncio.run(web_dbt.run_dbt_model_task("no_such_model", cascade=False))
    assert (clone / PROFILES).read_bytes() == (origin / PROFILES).read_bytes()
    (clone / PROFILES).unlink()
    watcher_runner.run_dbt_command(clone, [])
    assert (clone / PROFILES).read_bytes() == (origin / PROFILES).read_bytes()


def test_a_project_named_like_a_yaml_word_inits_clones_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`on`, `null`, `yes` ...: YAML reads the bare word as a boolean or null; dbt failed."""
    origin_on = tmp_path / "on"
    _init(origin_on, tmp_path / "home")
    _git(origin_on, "init", "-q")
    _git(origin_on, "add", "-A")
    _git(origin_on, "commit", "-qm", "project")
    monkeypatch.chdir(origin_on)
    code, output = _invoke(["run"])
    assert code == 0, output
    copy = tmp_path / "copy"
    _git(tmp_path, "clone", "-q", str(origin_on), str(copy))
    monkeypatch.chdir(copy)
    code, output = _invoke(["run"])
    assert code == 0, output
    assert "Could not find profile" not in output
    assert (copy / PROFILES).read_bytes() == (origin_on / PROFILES).read_bytes()


def test_run_dbt_models_on_a_clone_without_dbt_project_names_both_files(clone: Path) -> None:
    """The scheduler/web/MCP refusal (#941) after the quiet recreate could not run."""
    from dango.transformation import run_dbt_models

    (clone / DBT_PROJECT).unlink()
    ok, output = run_dbt_models(clone)
    assert not ok
    assert "dbt/dbt_project.yml: missing" in output
    assert "dbt/profiles.yml: missing" in output and "missing too" in output
    assert "Could not find profile" not in output and "Traceback" not in output
    assert not (clone / PROFILES).exists()


def test_quiet_callers_never_raise_and_leave_dbt_to_report(clone: Path) -> None:
    from dango.transformation.dbt_profile import ensure_profiles_quietly

    (clone / DBT_PROJECT).write_bytes(b"name: [unclosed\n")
    ensure_profiles_quietly(clone)
    assert not (clone / PROFILES).exists()


# --- validate --------------------------------------------------------------------------


def test_validate_on_a_clone_warns_and_does_not_create_the_profile(clone: Path) -> None:
    before = {k: v for k, v in _tree(clone).items() if k.startswith("dbt/")}
    summary = ProjectValidator(clone).validate_all(display=False, include_connectivity=False)
    rows = {r.name: (r.status, r.message) for r in summary["results"]}
    status, message = rows["dbt: profiles.yml"]
    assert status == "warn", rows
    assert "dango sync" in message
    assert rows["dbt: Model validation"][0] == "warn", rows
    assert "Scaffold: dbt/profiles.yml" not in rows  # one row, not two
    assert {k: v for k, v in _tree(clone).items() if k.startswith("dbt/")} == before


# --- what is written (more in test_dbt_profile_write.py) -------------------------------


def test_profile_name_comes_from_dbt_project_not_project_yml(clone: Path) -> None:
    """A project renamed in project.yml keeps the dbt profile name dbt_project.yml uses."""
    from dango.transformation.dbt_profile import ensure_profiles_yml

    text = (clone / DBT_PROJECT).read_text(encoding="utf-8")
    (clone / DBT_PROJECT).write_text(
        text.replace("profile: 'shop'", "profile: 'renamed_profile'"), encoding="utf-8"
    )
    assert ensure_profiles_yml(clone)
    assert (clone / PROFILES).read_text(encoding="utf-8").count("\n'renamed_profile':\n") == 1


_KILL = textwrap.dedent(
    """
    import os, sys
    from tests.factories.failure_injection import hard_kill
    from pathlib import Path
    from dango.transformation import dbt_profile

    point = sys.argv[2]
    if point == "write":
        real_open = open
        class Half:
            def __init__(self, handle):
                self.handle = handle
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def write(self, text):
                self.handle.write(text[: len(text) // 2])
                self.handle.flush()
                hard_kill(9)
        dbt_profile.open = lambda *a, **k: Half(real_open(*a, **k))
    else:
        dbt_profile._place = lambda *a: hard_kill(9)
    dbt_profile.ensure_profiles_yml(Path(sys.argv[1]))
    """
)


@pytest.mark.parametrize("point", ["write", "place"])
def test_a_kill_at_any_step_leaves_no_partial_profile(clone: Path, point: str) -> None:
    from dango.transformation.dbt_profile import ensure_profiles_yml

    result = subprocess.run(
        [sys.executable, "-c", _KILL, str(clone), point],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert result.returncode == 9, result.stderr
    assert not os.path.lexists(clone / PROFILES)  # never a half-written profile
    assert ensure_profiles_yml(clone)  # the next command recreates it
    code, output = _invoke(["run"])
    assert code == 0, output
