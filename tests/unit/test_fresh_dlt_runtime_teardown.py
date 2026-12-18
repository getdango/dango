"""tests/unit/test_fresh_dlt_runtime_teardown.py

The `fresh_dlt_runtime` fixture leaves no dlt run context behind for later tests in the process.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import dlt
import pytest
from dlt.common.configuration.container import Container
from dlt.common.configuration.specs.pluggable_run_context import PluggableRunContext
from dlt.common.runtime.run_context import switch_context


@pytest.fixture
def _no_run_context_afterwards() -> Iterator[None]:
    """Requested before `fresh_dlt_runtime`, so this teardown runs after that fixture's."""
    yield
    assert PluggableRunContext not in Container(), "a dlt run context outlived the test"


@pytest.mark.unit
def test_a_run_context_pointed_at_a_project_does_not_outlive_the_test(
    _no_run_context_afterwards: None,
    fresh_dlt_runtime: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RUNTIME__DLTHUB_TELEMETRY", "false")
    monkeypatch.delenv("DLT_PROJECT_DIR", raising=False)
    (tmp_path / ".dlt").mkdir()
    (tmp_path / ".dlt" / "config.toml").write_text(
        "[load]\ntruncate_staging_dataset = true\n", encoding="utf-8"
    )

    switch_context(str(tmp_path))

    # the context holds this project's settings: whoever runs next must not get them
    assert dlt.config.get("load.truncate_staging_dataset", bool) is True
