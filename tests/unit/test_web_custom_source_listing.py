"""tests/unit/test_web_custom_source_listing.py

The web source list shows a custom source once, also when its configured name differs from the
name of its function.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from dango.ingestion.sources.custom_discovery import DiscoveredCustomSource
from dango.web import helpers


def _discovered(module: str, function: str) -> DiscoveredCustomSource:
    return DiscoveredCustomSource(
        module_name=module, function_name=function, source_name=function, docstring=""
    )


def _project(tmp_path: Path, sources: list[dict]) -> Path:
    (tmp_path / ".dango").mkdir()
    (tmp_path / ".dango" / "sources.yml").write_text(
        yaml.safe_dump({"version": "1.0", "sources": sources}), encoding="utf-8"
    )
    (tmp_path / "custom_sources").mkdir()
    return tmp_path


def _listed(root: Path, discovered: dict) -> list[str]:
    with (
        patch.object(helpers, "get_project_root", return_value=root),
        patch(
            "dango.ingestion.sources.custom_discovery.discover_custom_sources",
            return_value=discovered,
        ),
    ):
        return [s["name"] for s in helpers.load_sources_config()]


def _configured(name: str, module: str, function: str) -> dict:
    return {
        "name": name,
        "type": "dlt_native",
        "dlt_native": {"source_module": module, "source_function": function},
    }


@pytest.mark.unit
class TestCustomSourceListing:
    def test_a_renamed_custom_source_is_listed_once(self, tmp_path: Path) -> None:
        root = _project(tmp_path, [_configured("widgets", "widgets", "widgets_source")])
        found = {"widgets_source": _discovered("widgets", "widgets_source")}
        assert _listed(root, found) == ["widgets"]

    def test_a_custom_source_with_no_entry_is_still_listed(self, tmp_path: Path) -> None:
        root = _project(tmp_path, [])
        found = {"widgets_source": _discovered("widgets", "widgets_source")}
        assert _listed(root, found) == ["widgets_source"]

    def test_another_function_in_another_module_is_still_listed(self, tmp_path: Path) -> None:
        root = _project(tmp_path, [_configured("widgets", "widgets", "widgets_source")])
        found = {"gadgets_source": _discovered("gadgets", "gadgets_source")}
        assert _listed(root, found) == ["widgets", "gadgets_source"]

    def test_the_same_function_name_in_another_module_is_still_listed(self, tmp_path: Path) -> None:
        root = _project(tmp_path, [_configured("widgets", "widgets", "source")])
        found = {"source": _discovered("gadgets", "source")}
        assert _listed(root, found) == ["widgets", "source"]
