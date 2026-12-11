"""tests/unit/test_source_wizard_ctrl_c.py

Ctrl+C at any question of ``dango source add`` cancels: nothing is added to sources.yml. The real
``inquirer.prompt`` runs, with only its terminal renderer replaced, because it is what turns a
Ctrl+C into an ordinary "no answer" unless told not to.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import click
import pytest

from dango.cli.source_wizard import SourceWizard
from dango.config import ConfigLoader

pytestmark = pytest.mark.unit

_CANCEL = object()


class _Render:
    """Answers each question by name; ``_CANCEL`` is a Ctrl+C at that question."""

    answers: dict[str, Any] = {}
    asked: list[str] = []

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def render(self, question: Any, _answers: Any = None) -> Any:
        self.asked.append(question.name)
        value = self.answers[question.name]
        if value is _CANCEL:
            raise KeyboardInterrupt
        return value


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from dango.cli.init import ProjectInitializer

    monkeypatch.chdir(tmp_path)
    initializer = ProjectInitializer(tmp_path)
    (tmp_path / ".dango").mkdir()
    ConfigLoader(tmp_path).save_config(initializer._create_blank_config())
    return tmp_path


def _run(project: Path, answers: dict[str, Any]) -> tuple[bool, SourceWizard]:
    _Render.answers, _Render.asked = answers, []
    wizard = SourceWizard(project)
    with (
        patch.object(sys.modules["inquirer.prompt"], "ConsoleRender", _Render),
        patch.object(SourceWizard, "_print_git_warnings"),
    ):
        return wizard.run(), wizard


def _source_names(project: Path) -> list[str]:
    return [s.name for s in ConfigLoader(project).load_config().sources.sources]


def _chess(project: Path, monkeypatch: pytest.MonkeyPatch, **answers: Any) -> bool:
    """The wizard for a source with a resource picker and the empty-sync question."""
    from dango.cli import source_wizard
    from dango.ingestion.sources import get_source_metadata

    monkeypatch.setattr(SourceWizard, "_select_source_flat", lambda self: "salesforce")
    monkeypatch.setattr(SourceWizard, "_handle_oauth_setup", lambda self, *_a: None)
    monkeypatch.setattr(SourceWizard, "_get_source_name", lambda self, *_a: "games")
    monkeypatch.setattr(SourceWizard, "_collect_parameters", lambda self, *_a: {})
    monkeypatch.setattr(source_wizard, "normalize_params", lambda *_a: None)
    assert get_source_metadata("salesforce")["available_resources"]
    ran, _ = _run(project, answers)
    return ran


def test_ctrl_c_at_the_resource_picker_saves_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _chess(project, monkeypatch, resources=_CANCEL, empty_sync_choice="Keep") is False

    assert _source_names(project) == []
    assert "Wizard cancelled" in capsys.readouterr().out
    assert _Render.asked == ["resources"]


def test_ctrl_c_at_the_empty_sync_question_saves_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = _chess(project, monkeypatch, resources=["accounts"], empty_sync_choice=_CANCEL)

    assert ran is False
    assert _Render.asked == ["resources", "empty_sync_choice"]
    assert _source_names(project) == []


def test_ctrl_c_at_the_date_format_question_cancels(project: Path) -> None:
    from rich.console import Console

    from dango.cli.date_format_prompt import ask_date_formats

    data = project / "data"
    data.mkdir()
    (data / "a.csv").write_text("d\n01/02/2024\n03/04/2024\n", encoding="utf-8")
    _Render.answers, _Render.asked = {"order": _CANCEL}, []

    with (
        patch.object(sys.modules["inquirer.prompt"], "ConsoleRender", _Render),
        pytest.raises(KeyboardInterrupt),
    ):
        ask_date_formats(project, {"directory": "data"}, Console())

    assert _Render.asked == ["order"]


def test_ctrl_c_at_the_open_env_question_does_not_go_on(tmp_path: Path) -> None:
    from dango.cli.env_helpers import guide_env_setup

    env_file = tmp_path / ".env"
    env_file.write_text("KEY=\n", encoding="utf-8")
    _Render.answers, _Render.asked = {"open_file": _CANCEL}, []

    with (
        patch.object(sys.modules["inquirer.prompt"], "ConsoleRender", _Render),
        patch("click.prompt") as press_enter,
        pytest.raises(KeyboardInterrupt),
    ):
        guide_env_setup(env_file, [{"name": "KEY"}], "s")

    press_enter.assert_not_called()


def test_ctrl_c_at_the_analysis_question_keeps_the_saved_source_and_says_so(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This question comes after the save, so it cannot cancel the source; it must not say so."""
    from dango.cli import source_wizard

    monkeypatch.setattr(
        "dango.analysis.templates.generate_metrics_for_source", lambda *_a: [object()]
    )

    def interrupted(*_a: Any, **_k: Any) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(source_wizard.Confirm, "ask", interrupted)

    ran = _chess(project, monkeypatch, resources=["accounts"], empty_sync_choice="Keep")

    out = capsys.readouterr().out
    assert ran is True
    assert _source_names(project) == ["games"]
    assert "Wizard cancelled" not in out
    assert "already saved" in out


def test_no_wizard_prompt_swallows_ctrl_c() -> None:
    """Every ``inquirer.prompt`` call of the wizard's modules passes the flag.

    The exception is the credential-validation menu, which treats no answer as "cancel".
    """
    import ast

    import dango

    root = Path(dango.__file__).parent / "cli"
    missing: list[str] = []
    cancels_itself: list[str] = []
    for name in ("source_wizard.py", "date_format_prompt.py", "env_helpers.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        for function in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                func = ast.unparse(node.func)
                if func in ("inquirer.prompt", "prompt") and not any(
                    k.arg == "raise_keyboard_interrupt" for k in node.keywords
                ):
                    if function.name == "handle_validation_result":
                        cancels_itself.append(function.name)
                    else:
                        missing.append(f"{name}:{node.lineno}")
    assert missing == []
    assert cancels_itself == ["handle_validation_result"]


def test_ctrl_c_at_the_config_overwrite_question_keeps_it_and_says_so(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Asked after the save: no "Could not write config template" for a Ctrl+C."""
    from dango.ingestion.sources import SOURCE_REGISTRY

    source_type, metadata = next(
        (k, v) for k, v in SOURCE_REGISTRY.items() if v.get("default_config")
    )
    key = next(iter(metadata["default_config"]))
    config = project / ".dlt" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(f'[sources.{source_type}]\n{key} = "mine"\n', encoding="utf-8")

    with patch("click.confirm", side_effect=click.Abort):
        SourceWizard(project)._write_config_template(source_type, metadata)

    out = capsys.readouterr().out
    assert f"Kept the existing '{key}' config" in out
    assert "Could not write" not in out
    assert f'{key} = "mine"' in config.read_text(encoding="utf-8")
