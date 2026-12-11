"""tests/unit/test_ci_stale_ignores.py

Tests for scripts/check_stale_ignores.py: an ignored advisory that pip-audit no longer
reports must fail, and an audit that produced no usable report must not pass.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"


@pytest.fixture()
def script(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))  # it imports its sibling check_audit_ignores
    path = SCRIPTS / "check_stale_ignores.py"
    spec = importlib.util.spec_from_file_location("check_stale_ignores", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _audit(monkeypatch, script, stdout: str, returncode: int = 1) -> None:
    def fake_run(command, **kwargs):
        assert command == ["pip-audit", "-f", "json"]  # no ignores
        return subprocess.CompletedProcess(command, returncode, stdout, "boom")

    monkeypatch.setattr(script.subprocess, "run", fake_run)


def _report(*vulns: dict) -> str:
    return json.dumps({"dependencies": [{"name": "p", "version": "1", "vulns": list(vulns)}]})


def _ignores(tmp_path: Path, *ids: str) -> str:
    path = tmp_path / "ignores.txt"
    path.write_text("".join(f"{i}  # r, expires 2027-01-10\n" for i in ids), encoding="utf-8")
    return str(path)


def test_every_ignore_still_reported_passes(script, monkeypatch, tmp_path):
    _audit(monkeypatch, script, _report({"id": "PYSEC-1", "aliases": ["CVE-2"]}))
    assert script.main([_ignores(tmp_path, "PYSEC-1", "CVE-2")]) == 0


def test_ignore_no_longer_reported_fails_and_is_named(script, monkeypatch, tmp_path, capsys):
    _audit(monkeypatch, script, _report({"id": "PYSEC-1", "aliases": []}))
    assert script.main([_ignores(tmp_path, "PYSEC-1", "PYSEC-9")]) == 1
    err = capsys.readouterr().err
    assert "PYSEC-9" in err and "PYSEC-1:" not in err


def test_clean_audit_makes_every_ignore_stale(script, monkeypatch, tmp_path):
    _audit(monkeypatch, script, _report(), returncode=0)
    assert script.main([_ignores(tmp_path, "PYSEC-1")]) == 1


@pytest.mark.parametrize("stdout", ["", "not json", "{}"])
def test_unusable_report_fails(script, monkeypatch, tmp_path, capsys, stdout):
    _audit(monkeypatch, script, stdout)
    assert script.main([_ignores(tmp_path, "PYSEC-1")]) == 1
    assert "could not check" in capsys.readouterr().err
