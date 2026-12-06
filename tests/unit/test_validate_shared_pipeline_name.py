"""tests/unit/test_validate_shared_pipeline_name.py

`dango validate` warns, without failing, when two sources use one dlt pipeline name.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dango.cli.validate import ProjectValidator
from tests.factories.dlt_state_projects import isolate_home, project

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _throwaway_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    isolate_home(monkeypatch, tmp_path / "home")


def native(name: str, pipeline_name: str | None = None) -> dict[str, Any]:
    block: dict[str, Any] = {"source_module": "fixture_module", "source_function": "make"}
    if pipeline_name:
        block["pipeline_name"] = pipeline_name
    return {"name": name, "type": "dlt_native", "dlt_native": block}


def warnings_for(tmp_path: Path, *sources: dict[str, Any]) -> list[Any]:
    validator = ProjectValidator(project(tmp_path, "p", *sources))
    validator._check_dataset_collisions()
    return [result for result in validator.results if result.name.startswith("Pipeline:")]


@pytest.mark.parametrize(
    "sources",
    [
        (native("x", "shared"), native("y", "shared")),
        (native("x", "Shared"), native("y", "shared")),
        # a pipeline_name that is the name of another source, whose pipeline is named after it
        (native("x"), native("y", "x")),
        ({"name": "x", "type": "chess"}, native("y", "x")),
    ],
    ids=["same", "case", "another-source", "registry-source"],
)
def test_sources_on_one_pipeline_name_are_warned_about(
    tmp_path: Path, sources: tuple[dict[str, Any], ...]
) -> None:
    (warning,) = warnings_for(tmp_path, *sources)

    assert warning.status == "warn"  # does not fail the validation
    assert "'x' and 'y' use the same dlt pipeline name" in warning.message
    assert "--full-refresh" in warning.message
    assert "before any other sync" in warning.message


@pytest.mark.parametrize(
    "sources",
    [
        (native("x"), native("y")),
        (native("x", "one"), native("y", "two")),
        # a file source has no dlt pipeline
        (
            {"name": "x", "type": "csv", "csv": {"directory": "data/x"}},
            native("y", "x"),
        ),
    ],
    ids=["own-names", "different", "file-source"],
)
def test_other_sources_are_not(tmp_path: Path, sources: tuple[dict[str, Any], ...]) -> None:
    assert warnings_for(tmp_path, *sources) == []
