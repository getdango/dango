"""tests/unit/test_prepush.py

Tests for scripts/prepush.py: changed-file listing, module-to-test mapping, step order.
"""

import importlib.util
import subprocess
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "prepush", Path(__file__).resolve().parents[2] / "scripts" / "prepush.py"
)
assert _spec and _spec.loader
prepush = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prepush)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Temp git repo with a base commit, then one commit plus one uncommitted edit."""
    monkeypatch.chdir(tmp_path)
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "dango").mkdir()
    (tmp_path / "dango" / "a.py").write_text("x = 1\n")
    (tmp_path / "dango" / "b.py").write_text("y = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _git(tmp_path, "branch", "base")
    (tmp_path / "dango" / "a.py").write_text("x = 2\n")
    _git(tmp_path, "commit", "-qam", "change a")
    (tmp_path / "dango" / "b.py").write_text("y = 2\n")
    return tmp_path


def test_changed_files_committed_and_uncommitted(repo: Path) -> None:
    assert prepush.changed_files("base") == ["dango/a.py", "dango/b.py"]


def test_changed_files_skips_deleted(repo: Path) -> None:
    (repo / "dango" / "b.py").unlink()
    assert prepush.changed_files("base") == ["dango/a.py"]


def test_select_tests_by_name_import_and_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    unit = tmp_path / "tests" / "unit"
    unit.mkdir(parents=True)
    (unit / "test_widget.py").write_text("")
    (unit / "test_other.py").write_text("from dango.core.widget import Widget\n")
    (unit / "test_unrelated.py").write_text("import dango.core.widgets_extra\n")
    (unit / "test_edited.py").write_text("")
    got = prepush.select_tests(["dango/core/widget.py", "tests/unit/test_edited.py"])
    assert got == [
        "tests/unit/test_edited.py",
        "tests/unit/test_other.py",
        "tests/unit/test_widget.py",
    ]


def test_step_order_and_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prepush, "has_tool", lambda name: name != "bandit")
    steps = prepush.build_steps(["dango/a.py", "CLAUDE.md"])
    assert [s[0] for s in steps] == [
        "ruff check",
        "ruff format",
        "mypy",
        "file sizes",
        "file headers",
        "docstrings",
        "claude-md validate",
        "bandit baseline",
    ]
    assert steps[-1][1] is None and "not installed" in steps[-1][2]


def test_stops_at_first_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(prepush, "changed_files", lambda base: ["dango/a.py"])
    monkeypatch.setattr(prepush, "select_tests", lambda files: [])
    ran: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if len(ran) == 2 else 0)

    monkeypatch.setattr(prepush, "has_tool", lambda name: True)
    monkeypatch.setattr(prepush.subprocess, "run", fake_run)
    assert prepush.main(["--base", "base"]) == 1
    assert len(ran) == 2
    assert "FAILED at step 'ruff format'" in capsys.readouterr().out
