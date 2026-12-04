"""tests/unit/test_late_table_messages.py

What the user is told when Dango cannot list a new table in their sources file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from rich.console import Console

from tests.factories.late_table_projects import (
    add_tables,
    first_sync,
    generate,
    sources_file_path,
    stripe_source,
)

pytestmark = pytest.mark.unit


class TestTheUserIsTold:
    def _report(self, root: Path, **kwargs: Any) -> str:
        from dango.transformation.sources_file import report_source_notices

        console = Console(record=True, width=40)
        report_source_notices(console, root, generate(root, **kwargs)["source_notices"])
        return console.export_text()

    def test_models_only_says_to_run_generate_not_to_edit_the_file(self, tmp_path: Path):
        first_sync(tmp_path)
        add_tables(tmp_path, "refunds")

        output = self._report(tmp_path, generate_schema_yml=False)

        assert "Run 'dango generate' without --models." in output
        assert "- name:" not in output
        assert output.isascii()

    def test_unreadable_file_says_to_fix_it_not_to_add_entries(self, tmp_path: Path):
        broken = first_sync(tmp_path) + b"  - [unclosed\n"
        sources_file_path(tmp_path).write_bytes(broken)
        add_tables(tmp_path, "refunds")

        output = self._report(tmp_path)

        assert "Fix the YAML in that file" in output
        assert "- name:" not in output

    def test_broken_and_withheld_tables_are_told_apart(self, tmp_path: Path):
        edited = first_sync(tmp_path) + b"# mine\n"
        sources_file_path(tmp_path).write_bytes(
            edited.replace(b"- name: orders", b"- name: renamed")
        )
        add_tables(tmp_path, "refunds")

        output = self._report(tmp_path)

        assert "No staging model is written until then for: refunds" in output
        assert "dbt fails until then: staging models exist for orders" in output
        assert output.isascii()

    def _edited_project(self, root: Path) -> None:
        edited = first_sync(root) + b"# mine\n"
        sources_file_path(root).write_bytes(edited)
        add_tables(root, "refunds")

    def _assert_message(self, output: str) -> None:
        text = " ".join(output.split())
        assert "dbt/models/staging/sources_shop.yml" in text
        assert "- name: refunds" in text
        named = [line for line in output.splitlines() if "Action needed" in line]
        assert named and all(line.isascii() for line in named)

    def test_dango_generate_names_the_file_and_the_table(self, tmp_path: Path):
        from dango.cli.commands.transform import generate

        self._edited_project(tmp_path)
        config = type("C", (), {})()
        config.sources = type("S", (), {"get_enabled_sources": lambda self: [stripe_source()]})()
        with (
            patch("dango.cli.utils.require_project_context", return_value=tmp_path),
            patch("dango.config.get_config", return_value=config),
        ):
            result = CliRunner().invoke(generate, [], obj={})

        assert result.exit_code == 0, result.output
        self._assert_message(result.output)

    def test_sync_prints_it_and_records_a_warning(self, tmp_path: Path):
        from dango.ingestion import dlt_runner
        from dango.utils.activity_log import log_activity

        self._edited_project(tmp_path)
        console = Console(record=True, width=60)
        outcome = {"status": "success", "source": "shop", "rows_loaded": 1}
        with (
            patch.object(dlt_runner, "console", console),
            patch.object(dlt_runner.DltPipelineRunner, "run_source", return_value=outcome),
            patch("dango.utils.post_sync.dispatch_post_sync_hooks", return_value=None),
            patch("dango.utils.activity_log.log_activity", wraps=log_activity) as logged,
        ):
            dlt_runner.run_sync(tmp_path, [stripe_source()], skip_dbt=True)

        self._assert_message(console.export_text())
        warnings = [c for c in logged.call_args_list if "sources_shop.yml" in str(c)]
        assert len(warnings) == 1 and "warning" in str(warnings[0])
