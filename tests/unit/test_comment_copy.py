"""tests/unit/test_comment_copy.py

A Dango write that would drop a user's comments saves a copy of the file first.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
import yaml
from click.testing import CliRunner

from dango.analysis.config import load_monitors_config, save_monitors_config
from dango.auth.admin import set_auth_enabled
from dango.cli.commands.seed import seed
from dango.cli.init import ProjectInitializer
from dango.cli.schema_manager import SchemaManager
from dango.config.credentials import CredentialManager
from dango.config.helpers import load_config, save_config
from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.schedules import load_schedules_config, save_schedules_config
from dango.exceptions import ConfigError
from dango.governance.pii_overrides import delete_pii_override, set_pii_override
from dango.ingestion.sources.setup_lifecycle import remove_source, set_source_enabled
from dango.ingestion.sources.setup_service import write_default_config
from dango.oauth.storage import OAuthStorage
from dango.security.legacy_backup_artifacts import find_legacy_backup_artifacts
from dango.transformation.generator import DbtModelGenerator
from dango.transformation.model_docs import remove_model_docs, upsert_model_docs
from dango.transformation.model_service import remove_model

NOTE = "# keep me: written by hand"


def _local(name: str) -> DataSource:
    return DataSource(
        name=name,
        type="local_files",
        local_files={"directory": f"data/uploads/{name}", "file_pattern": "*.csv"},
    )


@pytest.fixture
def project(tmp_path: Path, sample_config) -> Path:
    sample_config.sources.sources = [_local("orders"), _local("returns")]
    save_config(sample_config, tmp_path)
    return tmp_path


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _annotate(root: Path, rel: str, note: str = NOTE) -> bytes:
    path = root / rel
    path.write_bytes(note.encode("utf-8") + b"\n" + path.read_bytes())
    return path.read_bytes()


def _copies(root: Path, rel: str) -> list[Path]:
    base = root / ".dango" / "backups" / "comments"
    return sorted(p for p in base.glob(f"*/{rel}") if p.is_file())


def _assert_copied(root: Path, rel: str, original: bytes) -> Path:
    found = _copies(root, rel)
    assert [p.read_bytes() for p in found] == [original]
    return found[0]


def _no_copies(root: Path) -> bool:
    return not (root / ".dango" / "backups" / "comments").exists()


@pytest.mark.unit
class TestEveryWriterKeepsACopy:
    def test_sources_yml(self, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
        original = _annotate(project, ".dango/sources.yml")
        assert set_source_enabled(project, "orders", False)
        copy = _assert_copied(project, ".dango/sources.yml", original)
        assert NOTE not in (project / ".dango/sources.yml").read_text(encoding="utf-8")
        err = capsys.readouterr().err
        assert copy.relative_to(project).as_posix() in err
        assert ".dango/sources.yml" in err

    def test_project_yml_and_trailing_comment(self, project: Path) -> None:
        path = project / ".dango/project.yml"
        text = path.read_text(encoding="utf-8").replace("platform:\n", "platform:  # ports\n")
        path.write_text(text, encoding="utf-8", newline="\n")
        original = path.read_bytes()
        save_config(load_config(project), project)
        _assert_copied(project, ".dango/project.yml", original)

    def test_schedules_yml(self, project: Path) -> None:
        _write(project, ".dango/schedules.yml", f"{NOTE}\nschedules: []\n")
        original = (project / ".dango/schedules.yml").read_bytes()
        save_schedules_config(project, load_schedules_config(project))
        _assert_copied(project, ".dango/schedules.yml", original)

    def test_auth_yml(self, project: Path) -> None:
        _write(project, ".dango/auth.yml", f"enabled: false  {NOTE}\n")
        original = (project / ".dango/auth.yml").read_bytes()
        set_auth_enabled(project, enabled=True)
        _assert_copied(project, ".dango/auth.yml", original)

    def test_monitors_yml(self, project: Path) -> None:
        _write(project, ".dango/monitors.yml", f"{NOTE}\nenabled: true\nmonitors: []\n")
        original = (project / ".dango/monitors.yml").read_bytes()
        save_monitors_config(project, load_monitors_config(project))
        _assert_copied(project, ".dango/monitors.yml", original)

    def test_pii_overrides_yml(self, project: Path) -> None:
        set_pii_override(project, "s", "t", "c", "pii", "me")
        original = _annotate(project, ".dango/pii-overrides.yml")
        assert delete_pii_override(project, "s", "t", "c")
        _assert_copied(project, ".dango/pii-overrides.yml", original)

    def test_dbt_project_yml_on_seed_add(self, project: Path) -> None:
        _write(project, "dbt/dbt_project.yml", f"{NOTE}\nname: p\n")
        original = (project / "dbt/dbt_project.yml").read_bytes()
        csv = _write(project, "ref.csv", "id\n1\n")
        with patch("dango.cli.utils.find_project_root", return_value=project):
            result = CliRunner().invoke(seed, ["add", str(csv)])
        assert result.exit_code == 0, result.output
        _assert_copied(project, "dbt/dbt_project.yml", original)

    def test_model_schema_yml_after_dbt_run(self, project: Path) -> None:
        _write(project, "dbt/models/marts/m1.sql", "select 1 as id\n")
        _write(
            project,
            "dbt/models/marts/schema.yml",
            f"{NOTE}\nversion: 2\nmodels:\n  - name: m1\n",
        )
        original = (project / "dbt/models/marts/schema.yml").read_bytes()
        db = project / "w.duckdb"
        with duckdb.connect(str(db)) as conn:
            conn.execute("create schema marts")
            conn.execute("create table marts.m1 (id integer)")
        SchemaManager(project, db).update_schemas_for_models(["m1"])
        _assert_copied(project, "dbt/models/marts/schema.yml", original)

    def test_model_docs_update(self, project: Path) -> None:
        _write(project, "dbt/models/marts/schema.yml", f"{NOTE}\nmodels:\n  - name: m1\n")
        original = (project / "dbt/models/marts/schema.yml").read_bytes()
        assert upsert_model_docs(project, "marts", "m1", description="d")
        _assert_copied(project, "dbt/models/marts/schema.yml", original)

    def test_model_docs_file_removed(self, project: Path) -> None:
        _write(project, "dbt/models/marts/schema.yml", f"{NOTE}\nmodels:\n  - name: m1\n")
        original = (project / "dbt/models/marts/schema.yml").read_bytes()
        assert remove_model_docs(project, "marts", "m1")
        _assert_copied(project, "dbt/models/marts/schema.yml", original)

    @pytest.mark.parametrize("method", ["save_secrets", "save_config"])
    def test_dlt_toml_files(self, project: Path, method: str) -> None:
        rel = f".dlt/{method.removeprefix('save_')}.toml"
        _write(project, rel, f"{NOTE}\n[sources.a]\nk = 'v'\n")
        original = (project / rel).read_bytes()
        getattr(CredentialManager(project), method)({"sources": {"b": {"k": "w"}}})
        _assert_copied(project, rel, original)

    def test_oauth_storage_delete(self, project: Path) -> None:
        _write(project, ".dlt/secrets.toml", f"{NOTE}\n[sources.slack]\naccess_token = 'x'\n")
        original = (project / ".dlt/secrets.toml").read_bytes()
        assert OAuthStorage(project).delete("slack")
        _assert_copied(project, ".dlt/secrets.toml", original)

    def test_dlt_config_section_removed_with_source(self, project: Path) -> None:
        _write(project, ".dlt/config.toml", f"[sources.local_files]\n{NOTE}\nk = 1\n")
        original = (project / ".dlt/config.toml").read_bytes()
        remove_source(project, "returns")
        remove_source(project, "orders")
        _assert_copied(project, ".dlt/config.toml", original)

    def test_default_config_overwriting_a_value(self, project: Path) -> None:
        _write(
            project,
            ".dlt/config.toml",
            f"[sources.google_analytics]\nqueries = [\n  {NOTE}\n  1,\n]\n",
        )
        original = (project / ".dlt/config.toml").read_bytes()
        assert write_default_config(project, "google_analytics", confirm_overwrite=lambda k: True)
        _assert_copied(project, ".dlt/config.toml", original)


@pytest.mark.unit
class TestNothingToLose:
    def test_no_comments(self, project: Path) -> None:
        set_source_enabled(project, "orders", False)
        save_config(load_config(project), project)
        assert _no_copies(project)

    def test_hash_inside_values_is_not_a_comment(self, project: Path) -> None:
        _write(
            project,
            ".dango/schedules.yml",
            "schedules: []\nother:\n  a: \"x # y\"\n  b: 'p\n    # q'\n  c: |\n"
            "    # inside a block\n  d: e#f\n",
        )
        save_schedules_config(project, load_schedules_config(project))
        _write(project, ".dlt/secrets.toml", 'a = "x # y"\nb = \'# z\'\nc = """\n# m\n"""\n')
        CredentialManager(project).save_secrets({"d": "e"})
        assert _no_copies(project)

    def test_comment_after_a_block_scalar_is_a_comment(self, project: Path) -> None:
        _write(project, ".dango/schedules.yml", f"schedules: []\nc: |\n  text\n{NOTE}\n")
        original = (project / ".dango/schedules.yml").read_bytes()
        save_schedules_config(project, load_schedules_config(project))
        _assert_copied(project, ".dango/schedules.yml", original)

    def test_writer_that_keeps_comments(self, project: Path) -> None:
        _write(project, ".dlt/config.toml", f"{NOTE}\n[load]\nx = 1\n")
        assert write_default_config(project, "google_analytics")
        assert NOTE in (project / ".dlt/config.toml").read_text(encoding="utf-8")
        assert _no_copies(project)

    def test_dlt_templates(self, project: Path) -> None:
        manager = CredentialManager(project)
        manager.init_dlt_directory()
        manager.save_secrets({"sources": {"a": {"k": "v"}}})
        manager.save_config({"sources": {"a": {"k": "v"}}})
        assert _no_copies(project)

    def test_default_queries_template(self, project: Path) -> None:
        assert write_default_config(project, "google_analytics")
        CredentialManager(project).save_config({"sources": {"a": {"k": "v"}}})
        assert _no_copies(project)

    def test_dbt_project_template(self, project: Path) -> None:
        (project / "dbt" / "macros").mkdir(parents=True)
        ProjectInitializer(project)._create_dbt_project(load_config(project))
        csv = _write(project, "ref.csv", "id\n1\n")
        path = project / "dbt/dbt_project.yml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        # make seed add rewrite the template: its seeds schema is not set yet
        path.write_text(
            path.read_text(encoding="utf-8").replace("    +schema: seeds\n", ""),
            encoding="utf-8",
        )
        assert data["seeds"]
        before = path.read_bytes()
        with patch("dango.cli.utils.find_project_root", return_value=project):
            assert CliRunner().invoke(seed, ["add", str(csv)]).exit_code == 0
        assert path.read_bytes() != before
        assert _no_copies(project)

    def test_staging_templates(self, project: Path) -> None:
        generator = DbtModelGenerator(project)
        source = _local("orders")
        column: dict[str, Any] = {"name": "id", "type": "INTEGER", "tests": []}
        model = {
            "name": "stg_orders__t",
            "description": "d",
            "table_name": "t",
            "schema_name": "raw_orders",
            "columns": [column],
        }
        table = {"name": "t", "columns": [column]}
        _write(
            project,
            "dbt/models/staging/stg_orders.yml",
            generator.generate_staging_schema_yml(source, [model]),
        )
        _write(
            project,
            "dbt/models/staging/sources_orders.yml",
            generator.generate_sources_yml(source, "raw_orders", [table]),
        )
        assert upsert_model_docs(project, "staging", "stg_orders__t", description="new")
        assert remove_model_docs(project, "staging", "stg_orders__t")
        sources = yaml.safe_load(
            (project / "dbt/models/staging/sources_orders.yml").read_text(encoding="utf-8")
        )
        from dango.transformation.model_docs import _write_yaml

        _write_yaml(project / "dbt/models/staging/sources_orders.yml", sources)
        assert _no_copies(project)

    def test_user_comment_next_to_template_comments(self, project: Path) -> None:
        CredentialManager(project).init_dlt_directory()
        original = _annotate(project, ".dlt/secrets.toml")
        CredentialManager(project).save_secrets({"a": "b"})
        _assert_copied(project, ".dlt/secrets.toml", original)


@pytest.mark.unit
class TestCopySafety:
    def test_copies_never_overwrite_each_other(self, project: Path) -> None:
        first = _annotate(project, ".dango/sources.yml", "# one")
        set_source_enabled(project, "orders", False)
        second = _annotate(project, ".dango/sources.yml", "# two")
        set_source_enabled(project, "orders", True)
        found = _copies(project, ".dango/sources.yml")
        assert sorted(p.read_bytes() for p in found) == sorted([first, second])

    def test_no_rewrite_when_the_copy_cannot_be_saved(self, project: Path) -> None:
        original = _annotate(project, ".dango/sources.yml")
        _write(project, ".dango/backups", "a file where the folder should be")
        with pytest.raises(ConfigError, match="was not changed.*copy could not be saved"):
            set_source_enabled(project, "orders", False)
        assert (project / ".dango/sources.yml").read_bytes() == original
        assert not list((project / ".dango").glob("*.tmp"))

    def test_remove_model_removes_nothing_when_the_copy_cannot_be_saved(
        self, project: Path
    ) -> None:
        sql = _write(project, "dbt/models/marts/m1.sql", "select 1 as id\n")
        docs = _write(project, "dbt/models/marts/schema.yml", f"{NOTE}\nmodels:\n  - name: m1\n")
        _write(project, ".dango/backups", "a file")
        with pytest.raises(ConfigError, match="copy could not be saved"):
            remove_model(project, "m1", drop_table=False)
        assert sql.exists()
        assert docs.read_text(encoding="utf-8").startswith(NOTE)

    @pytest.mark.parametrize("others", ["", "  - name: m2\n    description: kept\n"])
    def test_remove_model_keeps_docs_when_the_sql_cannot_be_deleted(
        self, project: Path, monkeypatch: pytest.MonkeyPatch, others: str
    ) -> None:
        sql = _write(project, "dbt/models/marts/m1.sql", "select 1 as id\n")
        text = f"version: 2\nmodels:\n  - name: m1\n    description: by hand\n{others}"
        docs = _write(project, "dbt/models/marts/schema.yml", text)
        unlink = Path.unlink

        def held_open(path: Path, missing_ok: bool = False) -> None:
            if path.name == sql.name:
                raise PermissionError("held open by another program")
            unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", held_open)
        with pytest.raises(PermissionError, match="held open"):
            remove_model(project, "m1", drop_table=False)
        assert sql.exists()
        assert docs.read_bytes() == text.encode("utf-8")

    def test_a_caught_failure_still_says_why(self, project: Path) -> None:
        sql = _write(project, "dbt/models/marts/m1.sql", "select 1 as id\n")
        _write(
            project,
            ".dango/monitors.yml",
            f"{NOTE}\nenabled: true\nmonitors:\n- name: m\n  source_table: marts.m1\n"
            "  value_expression: COUNT(*)\n",
        )
        _write(project, ".dango/backups", "a file")
        result = remove_model(project, "m1", drop_table=False)
        assert not sql.exists()
        assert any("could not be saved" in warning for warning in result.warnings)

    def test_schema_sync_skips_only_the_file_it_cannot_copy(
        self, project: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write(project, "dbt/models/marts/m1.sql", "select 1 as id\n")
        _write(project, "dbt/models/intermediate/i1.sql", "select 1 as id\n")
        docs = _write(project, "dbt/models/marts/schema.yml", f"{NOTE}\nmodels:\n  - name: m1\n")
        _write(project, ".dango/backups", "a file")
        db = project / "w.duckdb"
        with duckdb.connect(str(db)) as conn:
            for schema, table in (("marts", "m1"), ("intermediate", "i1")):
                conn.execute(f"create schema {schema}")
                conn.execute(f"create table {schema}.{table} (id integer)")
        SchemaManager(project, db).update_schemas_for_models(["m1", "i1"])
        assert docs.read_text(encoding="utf-8").startswith(NOTE)
        assert (project / "dbt/models/intermediate/schema.yml").exists()
        assert "copy could not be saved" in " ".join(capsys.readouterr().out.split())

    def test_seed_add_keeps_dbt_project_when_the_copy_cannot_be_saved(self, project: Path) -> None:
        path = _write(project, "dbt/dbt_project.yml", f"{NOTE}\nname: p\n")
        _write(project, ".dango/backups", "a file")
        csv = _write(project, "ref.csv", "id\n1\n")
        with patch("dango.cli.utils.find_project_root", return_value=project):
            result = CliRunner().invoke(seed, ["add", str(csv)])
        assert result.exit_code == 0, result.output
        assert path.read_text(encoding="utf-8") == f"{NOTE}\nname: p\n"
        assert "copy could not be saved" in " ".join(result.output.split())
        assert (project / "dbt/seeds/ref.csv").exists()

    @pytest.mark.parametrize("mode", [0o600, 0o644, 0o400])
    def test_copy_permissions_are_not_wider(self, project: Path, mode: int) -> None:
        _annotate(project, ".dango/sources.yml")
        path = project / ".dango/sources.yml"
        if os.name == "posix":
            path.chmod(mode)
        old_umask = os.umask(0)
        try:
            set_source_enabled(project, "orders", False)
        finally:
            os.umask(old_umask)
        copy = _copies(project, ".dango/sources.yml")[0]
        if os.name == "posix":  # Windows does not enforce POSIX mode bits
            assert stat.S_IMODE(copy.stat().st_mode) == mode & 0o600

    def test_copies_are_ignored_by_git_without_project_rules(self, project: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=project, check=True)
        _write(project, ".dlt/secrets.toml", f"{NOTE}\na = 'b'\n")
        CredentialManager(project).save_secrets({"c": "d"})
        copy = _copies(project, ".dlt/secrets.toml")[0]
        result = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=project,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "backups" not in result.stdout
        assert copy.exists()

    def test_comment_copies_alone_are_not_legacy_backups(self, project: Path) -> None:
        _annotate(project, ".dango/sources.yml")
        set_source_enabled(project, "orders", False)
        assert _copies(project, ".dango/sources.yml")
        assert find_legacy_backup_artifacts(project) == []
        archive = _write(project, ".dango/backups/old.tar.gz", "x")
        assert find_legacy_backup_artifacts(project) == [archive.parent]

    def test_loader_output_is_unchanged(self, project: Path) -> None:
        data = {"a": "é", "b": [1, {"c": None}]}
        target = project / ".dango" / "schedules.yml"
        ConfigLoader(project).save_yaml(data, target)
        expected = yaml.safe_dump(data, default_flow_style=False, sort_keys=False, indent=2)
        assert target.read_bytes() == expected.encode("utf-8")
