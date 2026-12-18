"""tests/unit/test_config_env_docs_transaction.py

Round 3 of the config-write work: the `.env` value writers (web secrets page, `set_env_value`,
`unset_env_value`), the dbt docs files the MCP doc tools change, the template writers that check
before they write, and the lock's own rules. Each test makes a second writer act between the
first one's read and its save (see `config_race_helpers.SecondWriter`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from dango.cli.env_helpers import create_env_template
from dango.config.transaction import config_transaction, write_config_text
from dango.utils.project_env import read_env_text, set_env_value, unset_env_value
from tests.unit.config_race_helpers import SecondWriter
from tests.unit.test_web_secrets import HEADERS, _setup_admin_client

pytestmark = pytest.mark.unit


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / ".dango").mkdir()
    return tmp_path


def _env_keys(root: Path) -> set[str]:
    from dango.utils.env_file import parse_env_file

    return set(parse_env_file(read_env_text(root / ".env")))


def _template(env: Path, name: str) -> Any:
    return lambda: create_env_template(env, [{"name": name, "help": "h"}], backup=False)


class TestWebSecretsPageKeepsOtherKeys:
    def test_a_save_keeps_a_key_another_writer_added_meanwhile(self, project: Path) -> None:
        import dango.web.routes.secrets as secrets_routes

        (project / ".env").write_text("A=1\n", encoding="utf-8")
        client, _ = _setup_admin_client(project)
        second = SecondWriter(action=_template(project / ".env", "T_KEY"))
        real = secrets_routes.read_env_file

        def read_then_second_writer(root: Path) -> dict[str, str]:
            values = real(root)
            second.start_and_wait_a_moment()
            return values

        with patch.object(secrets_routes, "read_env_file", read_then_second_writer):
            response = client.post(
                "/api/secrets", json={"key": "W_KEY", "value": "x"}, headers=HEADERS
            )
        second.finish()

        assert response.status_code == 200, response.text
        assert _env_keys(project) == {"A", "W_KEY", "T_KEY"}

    def test_a_delete_keeps_a_key_another_writer_added_meanwhile(self, project: Path) -> None:
        import dango.web.routes.secrets as secrets_routes

        (project / ".env").write_text("A=1\nGONE=2\n", encoding="utf-8")
        client, _ = _setup_admin_client(project)
        second = SecondWriter(action=_template(project / ".env", "T_KEY"))
        real = secrets_routes.read_env_file

        def read_then_second_writer(root: Path) -> dict[str, str]:
            values = real(root)
            second.start_and_wait_a_moment()
            return values

        with patch.object(secrets_routes, "read_env_file", read_then_second_writer):
            response = client.delete("/api/secrets/GONE", headers=HEADERS)
        second.finish()

        assert response.status_code == 200, response.text
        assert _env_keys(project) == {"A", "T_KEY"}


class TestEnvValueHelpersHoldTheLock:
    def test_set_env_value_keeps_the_other_writer_waiting_until_it_is_done(
        self, project: Path
    ) -> None:
        from dango.utils import project_env

        env = project / ".env"
        env.write_text("A=1\n", encoding="utf-8")
        second = SecondWriter(action=lambda: set_env_value(env, "OTHER", "2"))
        real = project_env._write_env_file
        finished_inside: list[bool] = []

        def write_after_the_other_writer_tried(*args: Any, **kwargs: Any) -> Any:
            if not finished_inside:  # the other writer's own call comes later
                finished_inside.append(second.start_and_wait_a_moment())
            return real(*args, **kwargs)

        with patch.object(project_env, "_write_env_file", write_after_the_other_writer_tried):
            set_env_value(env, "MINE", "1")
        second.finish()

        assert finished_inside == [False]  # the other writer waited for the lock
        assert _env_keys(project) == {"A", "MINE", "OTHER"}

    def test_unset_env_value_keeps_the_other_writer_waiting_until_it_is_done(
        self, project: Path
    ) -> None:
        from dango.utils import project_env

        env = project / ".env"
        env.write_text("A=1\nGONE=2\n", encoding="utf-8")
        second = SecondWriter(action=lambda: set_env_value(env, "OTHER", "2"))
        real = project_env._write_env_file
        finished_inside: list[bool] = []

        def write_after_the_other_writer_tried(*args: Any, **kwargs: Any) -> Any:
            if not finished_inside:  # the other writer's own call comes later
                finished_inside.append(second.start_and_wait_a_moment())
            return real(*args, **kwargs)

        with patch.object(project_env, "_write_env_file", write_after_the_other_writer_tried):
            assert unset_env_value(env, "GONE") is True
        second.finish()

        assert finished_inside == [False]
        assert _env_keys(project) == {"A", "OTHER"}


def _docs_project(root: Path) -> None:
    (root / ".dango").mkdir(exist_ok=True)
    (root / "dbt" / "models" / "marts").mkdir(parents=True, exist_ok=True)


class TestDbtDocsKeepParallelChanges:
    def test_two_model_docs_updates_keep_both_models(self, project: Path) -> None:
        from dango.transformation import model_docs

        _docs_project(project)
        model_docs.upsert_model_docs(project, "marts", "base", description="x")
        second = SecondWriter(
            action=lambda: model_docs.upsert_model_docs(project, "marts", "mb", description="b")
        )
        real = model_docs._load_yaml

        def load_then_second_writer(path: Path) -> Any:
            data = real(path)
            second.start_and_wait_a_moment()
            return data

        with patch.object(model_docs, "_load_yaml", load_then_second_writer):
            model_docs.upsert_model_docs(project, "marts", "ma", description="a")
        second.finish()

        data = yaml.safe_load((project / "dbt/models/marts/schema.yml").read_text("utf-8"))
        assert {m["name"] for m in data["models"]} == {"base", "ma", "mb"}

    def test_remove_model_docs_keeps_a_model_added_meanwhile(self, project: Path) -> None:
        from dango.transformation import model_docs

        _docs_project(project)
        model_docs.upsert_model_docs(project, "marts", "old", description="o")
        second = SecondWriter(
            action=lambda: model_docs.upsert_model_docs(project, "marts", "new", description="n")
        )
        real = model_docs._load_yaml

        def load_then_second_writer(path: Path) -> Any:
            data = real(path)
            second.start_and_wait_a_moment()
            return data

        with patch.object(model_docs, "_load_yaml", load_then_second_writer):
            model_docs.remove_model_docs(project, "marts", "old")
        second.finish()

        data = yaml.safe_load((project / "dbt/models/marts/schema.yml").read_text("utf-8"))
        assert {m["name"] for m in data["models"]} == {"new"}

    def test_two_source_table_docs_updates_keep_both_tables(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dango.cli.commands import mcp_docs
        from dango.transformation import model_docs

        _docs_project(project)
        staging = project / "dbt" / "models" / "staging"
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "sources_shop.yml").write_text(
            yaml.safe_dump(
                {
                    "version": 2,
                    "sources": [
                        {"name": "shop", "tables": [{"name": "orders"}, {"name": "items"}]}
                    ],
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(mcp_docs, "_get_project_root", lambda: project)
        second = SecondWriter(
            action=lambda: mcp_docs.update_source_table_docs("shop", "items", description="i")
        )
        real = model_docs._load_yaml

        def load_then_second_writer(path: Path) -> Any:
            data = real(path)
            second.start_and_wait_a_moment()
            return data

        with patch.object(model_docs, "_load_yaml", load_then_second_writer):
            result = mcp_docs.update_source_table_docs("shop", "orders", description="o")
        second.finish()

        assert result["status"] == "updated"
        data = yaml.safe_load((staging / "sources_shop.yml").read_text("utf-8"))
        tables = {t["name"]: t.get("description") for t in data["sources"][0]["tables"]}
        assert tables == {"orders": "o", "items": "i"}


class TestNotAProjectFolder:
    def test_writing_an_env_template_leaves_no_dango_folder_behind(self, tmp_path: Path) -> None:
        create_env_template(tmp_path / ".env", [{"name": "K", "help": "h"}], backup=False)

        assert (tmp_path / ".env").exists()
        assert not (tmp_path / ".dango").exists()

    def test_write_config_text_leaves_no_dango_folder_behind(self, tmp_path: Path) -> None:
        write_config_text(tmp_path, tmp_path / "x.yml", "a: 1\n")

        assert (tmp_path / "x.yml").read_text() == "a: 1\n"
        assert not (tmp_path / ".dango").exists()


class TestNestedWriteKeepsTheCrossProcessLock:
    def test_a_second_process_waits_until_the_outer_transaction_ends(self, project: Path) -> None:
        lock = project / ".dango" / "state" / "config.lock"
        probe = (
            "import sys; from pathlib import Path; "
            "from dango.utils.file_lock import exclusive_file_lock; "
            "with_lock = exclusive_file_lock(Path(sys.argv[1]), 1.0); "
            "held = with_lock.__enter__(); print('HELD' if held else 'WAITED_OUT')"
        )

        def other_process() -> str:
            return (
                subprocess.run(
                    [sys.executable, "-c", probe, str(lock)],
                    env=dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p)),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                .stdout.strip()
                .splitlines()[-1]
            )

        with config_transaction(project):
            write_config_text(project, project / ".dango" / "inner.yml", "a: 1\n")  # nested
            while_held = other_process()
        after = other_process()

        assert while_held == "WAITED_OUT"  # the inner write did not let go of the OS lock
        assert after == "HELD"


class TestTemplateWritersCheckUnderTheLock:
    def _blocked_while_locked(self, project: Path, make: Any, secrets: Path) -> None:
        errors: list[BaseException] = []

        def run() -> None:
            try:
                make()
            except BaseException as exc:  # reported below
                errors.append(exc)

        thread = threading.Thread(target=run)
        with config_transaction(project):
            thread.start()
            thread.join(timeout=0.7)
            waiting = thread.is_alive()  # it must wait for us, not check and write
            secrets.parent.mkdir(exist_ok=True)
            secrets.write_text("[sources.s]\ntoken = 'keep'\n", encoding="utf-8")
        thread.join(timeout=30)

        assert errors == []
        assert waiting
        assert "keep" in secrets.read_text(encoding="utf-8")

    def test_oauth_storage_does_not_overwrite_a_secrets_file_saved_meanwhile(
        self, project: Path
    ) -> None:
        from dango.oauth.storage import OAuthStorage

        self._blocked_while_locked(
            project, lambda: OAuthStorage(project), project / ".dlt" / "secrets.toml"
        )

    def test_init_dlt_directory_does_not_overwrite_a_secrets_file_saved_meanwhile(
        self, project: Path
    ) -> None:
        from dango.config.credentials import CredentialManager

        (project / ".dlt").mkdir()
        (project / ".dlt" / "config.toml").write_text("[load]\n", encoding="utf-8")
        self._blocked_while_locked(
            project,
            CredentialManager(project).init_dlt_directory,
            project / ".dlt" / "secrets.toml",
        )


@pytest.mark.skipif(shutil.which("git") is None, reason="git unavailable")
class TestLeftoverCredentialTempFilesAreIgnored:
    NAMES = (
        ".env.0123456789abcdef0123456789abcdef.tmp",
        ".dlt/secrets.toml.0123456789abcdef0123456789abcdef.tmp",
        ".dlt/.secrets.toml.0123456789abcdef0123456789abcdef.tmp",
    )

    def _ignored(self, root: Path) -> list[bool]:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        return [
            subprocess.run(["git", "check-ignore", "-q", name], cwd=root).returncode == 0
            for name in self.NAMES
        ]

    def test_a_new_projects_gitignore_covers_them(self, tmp_path: Path) -> None:
        from dango.cli.init import ProjectInitializer

        initializer = ProjectInitializer(tmp_path)
        initializer._create_gitignore()

        assert self._ignored(tmp_path) == [True, True, True]

    def test_the_patterns_added_to_an_existing_gitignore_cover_them(self, tmp_path: Path) -> None:
        from dango.config.credentials import ensure_sensitive_artifact_gitignores

        ensure_sensitive_artifact_gitignores(tmp_path)

        assert self._ignored(tmp_path) == [True, True, True]
