"""tests/unit/test_secret_text_paths.py

Secrets stay out of four places that used to show them: the background web server's
``web.log``, MCP tool error results, ``dango.log`` lines about webhook requests, and the
"Invalid YAML" message for a line holding a password.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import structlog
import yaml
from click.testing import CliRunner

from dango.logging import close_file_handlers, configure_logging

pytestmark = pytest.mark.unit

ENV_CANARY = "canary-env-6c1e0d93aa"
TOML_CANARY = "canary-toml-07f2b5c4d1"
URL_CANARY = "canary-urlpw-9a3e71"
CANARIES = [ENV_CANARY, TOML_CANARY, URL_CANARY]
DSN = f"postgresql://admin:{URL_CANARY}@db.example/x"
HOOK_SECRET = "hooksecret-41d8e2b7f0"
HOOK_URL = f"https://alerts.example.com/hooks/{HOOK_SECRET}"


def _plant(root: Path) -> None:
    (root / ".env").write_text(f"FOO_TOKEN={ENV_CANARY}\n", encoding="utf-8")
    (root / ".dlt").mkdir(exist_ok=True)
    (root / ".dlt" / "secrets.toml").write_text(
        f'[sources.foo]\nclient_secret = "{TOML_CANARY}"\n', encoding="utf-8"
    )
    (root / ".dango" / "logs").mkdir(parents=True, exist_ok=True)
    (root / ".dango" / "project.yml").write_text("name: p\n", encoding="utf-8")


def _assert_clean(text: str) -> None:
    for canary in CANARIES:
        assert canary not in text


# --- C01: web.log of the background web server ------------------------------------------------

_APP = textwrap.dedent(
    f"""
    import logging, sys
    print("printed {ENV_CANARY} line")
    print("to stderr {TOML_CANARY} line", file=sys.stderr)
    logging.getLogger("uvicorn.error").error("uvicorn says {DSN}")
    raise RuntimeError("boom {ENV_CANARY}")
    """
)


def test_web_server_output_is_masked(tmp_path: Path) -> None:
    _plant(tmp_path)
    (tmp_path / "leaky_app.py").write_text(_APP, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "DANGO_LOG_LEVEL"}
    env["DANGO_PROJECT_ROOT"] = str(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), *(p for p in sys.path if p)])
    log_path = tmp_path / ".dango" / "web.log"
    # stdout and stderr share one file, as in start_fastapi_server
    with open(log_path, "w", encoding="utf-8") as handle:
        done = subprocess.run(
            [sys.executable, "-m", "dango.web.uvicorn_masked", "leaky_app:app"]
            + ["--host", "127.0.0.1", "--port", "0", "--log-level", "info"],
            cwd=str(tmp_path),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            timeout=120,
            check=False,
        )
    text = log_path.read_text(encoding="utf-8")

    assert done.returncode != 0, text
    _assert_clean(text)
    for kept in ("printed ", "to stderr ", "uvicorn says ", "boom ", "Traceback"):
        assert kept in text
    assert "[REDACTED]" in text


# --- C01: MCP tool errors ---------------------------------------------------------------------


@pytest.fixture
def mcp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _plant(tmp_path)
    monkeypatch.setenv("DANGO_PROJECT_ROOT", str(tmp_path))
    return tmp_path


def _boom(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError(f"connect failed {DSN} token={ENV_CANARY} {TOML_CANARY}")


def test_mcp_governance_error_is_masked(mcp_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dango.cli.commands import mcp_governance

    monkeypatch.setattr("dango.governance.schema_drift.get_drift_history", _boom)
    result = mcp_governance.get_schema_drift()
    _assert_clean(json.dumps(result))
    assert "connect failed" in result["error"]


def test_mcp_model_error_is_masked(mcp_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dango.cli.commands import mcp_models

    monkeypatch.setattr("dango.transformation.model_service.create_model", _boom)
    result = mcp_models.create_model("m", "marts", sql="select 1")
    _assert_clean(json.dumps(result))
    assert "connect failed" in result["error"]


def test_mcp_catalog_error_is_masked(mcp_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dango.cli.commands import mcp_server

    (mcp_root / "data").mkdir()
    (mcp_root / "data" / "warehouse.duckdb").write_bytes(b"")
    monkeypatch.setattr(mcp_server, "_connect_readonly_with_retry", _boom)
    result = mcp_server.get_catalog()
    _assert_clean(json.dumps(result))
    assert "connect failed" in result["error"]


def test_mcp_warehouse_error_is_masked(mcp_root: Path) -> None:
    from dango.cli.commands import mcp_debug

    try:
        _boom()
    except RuntimeError as e:
        result = mcp_debug._warehouse_error(e)
    _assert_clean(json.dumps(result))
    assert "connect failed" in result["error"]


def test_mcp_error_without_a_project_masks_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dango.cli.commands.mcp_helpers import _safe_error

    monkeypatch.setenv("DANGO_PROJECT_ROOT", str(tmp_path / "nowhere"))
    text = _safe_error(RuntimeError(f"failed {DSN}"))
    assert URL_CANARY not in text
    assert "failed" in text


# --- N9: webhook address in dango.log ---------------------------------------------------------


@pytest.fixture
def log_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.delenv("DANGO_LOG_LEVEL", raising=False)
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    levels = {n: logging.getLogger(n).level for n in ("httpx", "httpcore")}
    saved = structlog.get_config()
    _plant(tmp_path)
    configure_logging(
        log_level="DEBUG", log_dir=tmp_path / ".dango" / "logs", console_level="CRITICAL"
    )
    try:
        yield tmp_path
    finally:
        close_file_handlers()
        root_logger.handlers[:] = handlers
        root_logger.setLevel(level)
        for name, old in levels.items():
            logging.getLogger(name).setLevel(old)
        structlog.configure(**saved)
        structlog.contextvars.clear_contextvars()


def test_webhook_request_address_is_not_logged(log_project: Path) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    with httpx.Client(transport=transport) as client:
        client.post(HOOK_URL, json={"text": "sync done"})
    logging.getLogger("dango.test").warning("marker line")

    text = (log_project / ".dango" / "logs" / "dango.log").read_text(encoding="utf-8")
    assert "marker line" in text  # the file handler wrote
    assert HOOK_SECRET not in text


def test_httpx_warnings_still_reach_the_log(log_project: Path) -> None:
    logging.getLogger("httpx").warning("httpx trouble")
    text = (log_project / ".dango" / "logs" / "dango.log").read_text(encoding="utf-8")
    assert "httpx trouble" in text


# --- C05: "Invalid YAML" message ---------------------------------------------------------------

_BROKEN = f'sources:\n  - name: test\n    type: csv\n    password: "{ENV_CANARY}\n'


def _yaml_error(text: str) -> yaml.YAMLError:
    try:
        yaml.safe_load(text)
    except yaml.YAMLError as e:
        return e
    raise AssertionError("expected a YAML error")


def test_yaml_error_text_leaves_out_the_line() -> None:
    from dango.utils.yaml_errors import yaml_error_text

    error = _yaml_error(_BROKEN)
    assert ENV_CANARY in str(error)  # PyYAML itself quotes the line
    text = yaml_error_text(error)
    assert ENV_CANARY not in text
    assert "line 4" in text  # where the problem is stays
    assert "quoted scalar" in text


def test_yaml_error_text_of_other_errors() -> None:
    from dango.utils.yaml_errors import yaml_error_text

    assert yaml_error_text(yaml.YAMLError("plain")) == "plain"
    assert yaml_error_text(ValueError("x")) == "x"


def test_source_edit_does_not_show_the_line(tmp_path: Path) -> None:
    from dango.cli.commands.source import source_edit

    (tmp_path / ".dango").mkdir()
    sources_file = tmp_path / ".dango" / "sources.yml"
    original = "sources:\n  - name: test\n    type: csv\n"
    sources_file.write_text(original, encoding="utf-8")

    with (
        patch("click.edit", return_value=_BROKEN),
        patch.dict("os.environ", {"EDITOR": "vim", "COLUMNS": "300"}),
    ):
        result = CliRunner().invoke(source_edit, obj={"project_root": str(tmp_path)})

    assert result.exit_code == 1
    assert "Invalid YAML" in result.output
    assert "quoted scalar" in result.output
    assert ENV_CANARY not in result.output
    assert sources_file.read_text(encoding="utf-8") == original


def test_model_docs_error_does_not_show_the_line(tmp_path: Path) -> None:
    from dango.transformation.model_docs import _load_yaml
    from dango.transformation.model_service import ModelServiceError

    path = tmp_path / "schema.yml"
    path.write_text(_BROKEN, encoding="utf-8")
    with pytest.raises(ModelServiceError) as caught:
        _load_yaml(path)
    text = "; ".join(caught.value.errors)
    assert "schema.yml is not valid YAML" in text
    assert ENV_CANARY not in text
