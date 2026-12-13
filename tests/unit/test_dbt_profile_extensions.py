"""tests/unit/test_dbt_profile_extensions.py

The dbt profiles Dango writes list no DuckDB extension. dbt-duckdb runs ``INSTALL`` for every
listed one, which downloads it, so listing any (``httpfs``, and ``parquet`` too) made the first
transform of a new project fail on a computer that cannot reach the extension server. DuckDB
loads both by itself when a model needs them.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dango.cli.commands.dev import _create_dev_profile
from dango.cli.init import ProjectInitializer
from dango.platform.cloud.resize import generate_dbt_profiles_yml

pytestmark = pytest.mark.unit


def _outputs(text: str) -> dict:
    profile = next(iter(yaml.safe_load(text).values()))
    return profile["outputs"]["dev"]


def _init(tmp_path: Path) -> str:
    initializer = ProjectInitializer(tmp_path)
    (tmp_path / "dbt" / "macros").mkdir(parents=True)
    initializer._create_dbt_project(initializer._create_blank_config())
    return (tmp_path / "dbt" / "profiles.yml").read_text(encoding="utf-8")


def _dev(tmp_path: Path) -> str:
    return _create_dev_profile(tmp_path, "p", tmp_path / "dev.duckdb").read_text(encoding="utf-8")


def _server(tmp_path: Path) -> str:
    return generate_dbt_profiles_yml("p", vcpus=2, ram_gb=4)


@pytest.mark.parametrize("write", [_init, _dev, _server], ids=["init", "dev", "server-resize"])
def test_profile_lists_no_extension_to_install(tmp_path: Path, write) -> None:
    outputs = _outputs(write(tmp_path))

    assert "extensions" not in outputs
    assert outputs["type"] == "duckdb"
    assert outputs["settings"]["memory_limit"]  # the rest of the profile is as before
