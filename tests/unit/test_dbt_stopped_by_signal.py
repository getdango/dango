"""tests/unit/test_dbt_stopped_by_signal.py

A dbt process stopped by a signal (for example killed when memory runs out) is reported as stopped
by the system, not as a model logic error.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from dango.cli.main import cli
from dango.transformation import run_dbt_models
from dango.transformation.failure_report import describe_failure, reason_line
from tests.factories.dbt_scaffold import write_dbt_scaffold


def _run_with_exit_code(tmp_path: Path, returncode: int) -> tuple[bool, str]:
    write_dbt_scaffold(tmp_path)
    done = subprocess.CompletedProcess(args=["dbt"], returncode=returncode, stdout="", stderr="")
    with (
        patch("dango.transformation._get_dbt_executable", return_value="dbt"),
        patch("dango.transformation.subprocess.run", return_value=done),
    ):
        return run_dbt_models(tmp_path)


@pytest.mark.unit
class TestRunDbtModelsSignal:
    @pytest.mark.parametrize("code", [-9, -15, -11, 137])
    def test_signal_exit_is_not_a_model_error(self, tmp_path: Path, code: int) -> None:
        ok, output = _run_with_exit_code(tmp_path, code)
        assert ok is False
        assert "stopped by the system" in output
        assert "out of memory" in output
        assert "model logic error" not in output
        assert "check dbt model files" not in output

    def test_signal_number_is_named(self, tmp_path: Path) -> None:
        _, output = _run_with_exit_code(tmp_path, -9)
        assert "signal 9" in output

    def test_next_step_is_retry_not_edit_models(self, tmp_path: Path) -> None:
        _, output = _run_with_exit_code(tmp_path, -9)
        assert "Suggested fix:" in output
        assert "retry" in output.lower()

    def test_ordinary_failure_keeps_its_wording(self, tmp_path: Path) -> None:
        _, output = _run_with_exit_code(tmp_path, 1)
        assert "model logic error" in output
        assert "stopped by the system" not in output

    def test_what_the_user_is_shown_names_the_cause(self, tmp_path: Path) -> None:
        _, output = _run_with_exit_code(tmp_path, -9)
        shown = " ".join(describe_failure(tmp_path, output).reason)
        assert "stopped by the system" in shown
        assert "stopped by the system" in reason_line(tmp_path, output)


@pytest.mark.unit
def test_dango_run_says_what_a_signal_exit_means(tmp_path: Path) -> None:
    (tmp_path / "dbt").mkdir()
    done = MagicMock(returncode=-9)
    with (
        patch("dango.cli.utils.require_project_context", return_value=tmp_path),
        patch("dango.cli.scaffold.enforce_scaffold"),
        patch("dango.utils.DbtLock"),
        patch("dango.transformation._get_dbt_executable", return_value="dbt"),
        patch(
            "dango.platform.common.metabase_lifecycle.stop_metabase_for_writes", return_value=False
        ),
        patch("dango.transformation.build_finalize.finalize_dbt_build"),
        patch("dango.transformation.build_finalize.summarize_run_results", return_value=None),
        patch("subprocess.run", return_value=done),
    ):
        result = CliRunner().invoke(cli, ["run"])
    assert result.exit_code != 0
    flat = " ".join(re.sub(r"\x1b\[[0-9;]*m", "", result.output).split())
    assert "exit code -9" in flat
    assert "stopped by the system" in flat
    assert "out of memory" in flat


@pytest.mark.unit
class TestSnapshotSignal:
    def _snapshot(self, tmp_path: Path, returncode: int) -> tuple[bool, str]:
        from dango.transformation import run_dbt_snapshots

        (tmp_path / "dbt").mkdir(exist_ok=True)
        done = subprocess.CompletedProcess(
            args=["dbt"], returncode=returncode, stdout="", stderr=""
        )
        with (
            patch("dango.transformation._get_dbt_executable", return_value="dbt"),
            patch("dango.transformation.subprocess.run", return_value=done),
        ):
            return run_dbt_snapshots(tmp_path)

    @pytest.mark.parametrize("code", [-9, 137])
    def test_signal_exit_is_not_a_snapshot_configuration_error(
        self, tmp_path: Path, code: int
    ) -> None:
        ok, output = self._snapshot(tmp_path, code)
        assert ok is False
        assert "stopped by the system" in output
        assert "out of memory" in output
        assert "retry: dango snapshot run" in output
        assert "Snapshot configuration error" not in output

    def test_ordinary_failure_keeps_its_wording(self, tmp_path: Path) -> None:
        _, output = self._snapshot(tmp_path, 1)
        assert "Snapshot configuration error" in output
        assert "stopped by the system" not in output
