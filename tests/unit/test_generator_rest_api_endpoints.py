"""tests/unit/test_generator_rest_api_endpoints.py

Staging generation for rest_api sources whose endpoints are mappings (as the wizard writes them),
and generation errors showing up in the sync notices.
"""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from typing import Any

import duckdb
import pytest
from rich.console import Console

from dango.config.models import DataSource, RESTAPISourceConfig, SourceType
from dango.transformation.generator import DbtModelGenerator
from dango.transformation.sources_file import report_source_notices


def _warehouse(root: Path, schema: str, tables: list[str]) -> None:
    db = root / "data" / "warehouse.duckdb"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(db))
    conn.execute(f'CREATE SCHEMA "{schema}"')
    for table in tables:
        conn.execute(f'CREATE TABLE "{schema}"."{table}" (id INTEGER, label VARCHAR)')
    conn.close()


def _source(endpoints: list[Any]) -> DataSource:
    config = RESTAPISourceConfig.model_construct(
        base_url="https://api.example.com", endpoints=endpoints
    )
    return DataSource.model_construct(
        name="api", type=SourceType.REST_API, enabled=True, rest_api=config
    )


@pytest.mark.unit
class TestMappingEndpoints:
    def test_wizard_style_endpoints_get_staging_models(self, tmp_path: Path) -> None:
        _warehouse(tmp_path, "raw_api", ["items", "order_lines"])
        source = _source(
            [
                {"path": "items", "name": "items", "paginator": {"type": "none"}},
                {"path": "/orders/lines/", "name": "order_lines", "primary_key": "id"},
            ]
        )
        summary = DbtModelGenerator(tmp_path).generate_all_models([source])
        assert summary["errors"] == []
        staging = tmp_path / "dbt" / "models" / "staging"
        assert (staging / "stg_api__items.sql").exists()
        assert (staging / "stg_api__order_lines.sql").exists()
        assert (staging / "sources_api.yml").exists()

    def test_name_missing_falls_back_to_path(self, tmp_path: Path) -> None:
        _warehouse(tmp_path, "raw_api", ["orders_lines"])
        source = _source([{"path": "/orders/lines/"}, {"path": "x", "name": ""}])
        endpoints = DbtModelGenerator(tmp_path)._get_source_endpoints(source)
        assert endpoints == ["orders_lines", "x"]

    def test_dlt_style_endpoint_mapping(self, tmp_path: Path) -> None:
        source = _source(
            [{"path": "p", "name": "named"}, {"endpoint": {"path": "q"}, "name": "nested"}]
        )
        endpoints = DbtModelGenerator(tmp_path)._get_source_endpoints(source)
        assert endpoints == ["named", "nested"]


@pytest.mark.unit
class TestGenerationErrorsAreVisible:
    def test_error_becomes_a_notice_that_is_printed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _warehouse(tmp_path, "raw_api", ["items"])
        gen = DbtModelGenerator(tmp_path)

        def boom(*_args: object, **_kwargs: object) -> Any:
            raise RuntimeError("template exploded")

        monkeypatch.setattr(gen, "_get_source_endpoints", boom)
        summary = gen.generate_all_models([_source(["items"])])
        assert summary["errors"] and summary["errors"][0]["source"] == "api"
        buf = StringIO()
        report_source_notices(Console(file=buf, width=200), tmp_path, summary["source_notices"])
        printed = buf.getvalue()
        assert "api" in printed
        assert "template exploded" in printed
        assert "dango generate" in printed


@pytest.mark.unit
def test_generate_command_prints_a_generation_error_once(tmp_path: Path) -> None:
    from unittest.mock import MagicMock, patch

    from click.testing import CliRunner

    from dango.cli.main import cli

    gen = DbtModelGenerator(tmp_path)
    _warehouse(tmp_path, "raw_api", ["items"])
    with patch.object(gen, "_get_source_endpoints", side_effect=RuntimeError("template exploded")):
        summary = gen.generate_all_models([_source(["items"])])
    config = MagicMock()
    config.sources.get_enabled_sources.return_value = [_source(["items"])]
    with (
        patch("dango.cli.utils.require_project_context", return_value=tmp_path),
        patch("dango.config.get_config", return_value=config),
        patch.object(DbtModelGenerator, "generate_all_models", return_value=summary),
    ):
        result = CliRunner().invoke(cli, ["generate"])
    assert "template exploded" in result.output
    assert result.output.count("template exploded") == 1
