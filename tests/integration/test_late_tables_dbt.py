"""tests/integration/test_late_tables_dbt.py

Real dlt pipeline and real dbt: a table that first appears in a later load does not break `dbt run`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import dlt
import pytest

from dango.config.models import DataSource, SourceType
from dango.transformation.generator import DbtModelGenerator
from tests.factories.dlt_state_projects import isolate_home

pytestmark = pytest.mark.integration


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    isolate_home(monkeypatch, tmp_path / "home")
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    dbt_dir = root / "dbt"
    (dbt_dir / "models" / "staging").mkdir(parents=True)
    (dbt_dir / "dbt_project.yml").write_text(
        "name: t\nversion: '1.0.0'\nprofile: t\nmodel-paths: [models]\n", encoding="utf-8"
    )
    (dbt_dir / "profiles.yml").write_text(
        "t:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: {(root / 'data' / 'warehouse.duckdb').as_posix()}\n",
        encoding="utf-8",
    )
    return root


def _load(root: Path, tmp_path: Path, *tables: str) -> None:
    pipeline = dlt.pipeline(
        "late_tables",
        destination=dlt.destinations.duckdb(str(root / "data" / "warehouse.duckdb")),
        dataset_name="raw_shop",
        pipelines_dir=str(tmp_path / "pipelines"),
    )
    pipeline.run(
        [dlt.resource([{"id": 1}], name=name, write_disposition="replace") for name in tables]
    )


def _generate(root: Path) -> None:
    source = DataSource(name="shop", type=SourceType.STRIPE)
    summary = DbtModelGenerator(root).generate_all_models([source], skip_customized=True)
    assert summary["errors"] == []


def _dbt_run(root: Path) -> str:
    result = subprocess.run(
        [
            str(Path(sys.executable).parent / "dbt"),
            "run",
            "--project-dir",
            str(root / "dbt"),
            "--profiles-dir",
            str(root / "dbt"),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=dict(os.environ),
        timeout=180,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_a_later_table_builds_when_the_sources_file_is_unedited(project: Path, tmp_path: Path):
    _load(project, tmp_path, "orders")
    _generate(project)
    assert "PASS=1 " in _dbt_run(project)

    _load(project, tmp_path, "orders", "refunds")
    _generate(project)

    assert "PASS=2 " in _dbt_run(project)


def test_edited_sources_file_keeps_dbt_working_until_the_user_adds_the_table(
    project: Path, tmp_path: Path
):
    _load(project, tmp_path, "orders")
    _generate(project)
    sources_file = project / "dbt" / "models" / "staging" / "sources_shop.yml"
    edited = sources_file.read_text(encoding="utf-8") + "# mine\n"
    sources_file.write_text(edited, encoding="utf-8", newline="\n")

    _load(project, tmp_path, "orders", "refunds")
    _generate(project)

    assert sources_file.read_text(encoding="utf-8") == edited
    assert "PASS=1 " in _dbt_run(project)

    sources_file.write_text(edited + "      - name: refunds\n", encoding="utf-8", newline="\n")
    _generate(project)
    assert "PASS=2 " in _dbt_run(project)


def test_first_write_beside_a_users_own_declaration_builds(project: Path, tmp_path: Path):
    """A table another schema file already declares is not declared a second time."""
    (project / "dbt" / "models" / "mine.yml").write_text(
        "version: 2\nsources:\n  - name: shop\n    schema: raw_shop\n    tables:\n"
        "      - name: orders\n",
        encoding="utf-8",
    )
    _load(project, tmp_path, "orders", "refunds")

    _generate(project)

    assert "PASS=2 " in _dbt_run(project)
