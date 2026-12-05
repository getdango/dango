"""tests/unit/test_log_write_redaction.py

Secret values are masked when written to sync logs, dango.log and MCP run_transform results.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import structlog

from dango.cli.commands import mcp_operations
from dango.logging import close_file_handlers, configure_logging, get_logger

ENV_CANARY = "canary-env-9f3a1c7e52"
TOML_CANARY = "canary-toml-b81d44a9e0"
URL_CANARY = "canary-urlpw-5521dd"
CANARIES = [ENV_CANARY, TOML_CANARY, URL_CANARY]
DSN = f"postgresql://admin:{URL_CANARY}@db.example/x"


def _plant(root: Path) -> None:
    (root / ".env").write_text(f"FOO_TOKEN={ENV_CANARY}\n", encoding="utf-8")
    (root / ".dlt").mkdir(exist_ok=True)
    (root / ".dlt" / "secrets.toml").write_text(
        f'[sources.foo]\nclient_secret = "{TOML_CANARY}"\n', encoding="utf-8"
    )
    (root / ".dango" / "logs").mkdir(parents=True, exist_ok=True)


def _assert_clean(text: str) -> None:
    for canary in CANARIES:
        assert canary not in text, text


# The real ``sync_trigger`` __main__, with only the config and the sync itself replaced.
_SHIM = textwrap.dedent(
    """
    import logging, runpy, sys
    from types import SimpleNamespace

    import dango.config.helpers
    import dango.ingestion
    import dango.platform.scheduling.history as history

    mode, env, toml, dsn = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
    source = SimpleNamespace(name="s1", type=SimpleNamespace(value="csv"))
    config = SimpleNamespace(sources=SimpleNamespace(get_source=lambda name: source))
    dango.config.helpers.load_config = lambda root: config
    history.record_start = lambda *args, **kwargs: 1
    history.record_failure = lambda *args, **kwargs: None

    def fake_run_sync(**kwargs):
        from rich.console import Console

        print("printed " + env)
        print("to stderr " + dsn, file=sys.stderr)
        Console().print("rich " + toml)
        logging.getLogger("lib").warning("stdlib %s", env)
        sys.stdout.write("split " + env[:6])
        sys.stdout.flush()
        sys.stdout.write(env[6:] + " done\\n")
        sys.stdout.write("no newline " + toml)
        if mode == "traceback":
            class Fatal(BaseException):
                pass

            raise Fatal("boom " + env + " " + dsn)
        raise RuntimeError("connection failed " + dsn + " " + env)

    dango.ingestion.run_sync = fake_run_sync
    sys.argv = ["sync_trigger", sys.argv[5]]
    runpy.run_module("dango.platform.scheduling.sync_trigger", run_name="__main__")
    """
)


def _run_child(root: Path, mode: str) -> subprocess.CompletedProcess[str]:
    payload = json.dumps({"project_root": str(root), "sources": ["s1"], "sync_id": "abc"})
    # CI sets DANGO_LOG_LEVEL=ERROR; these tests are about the records written below that level
    dropped = ("DANGO_PROJECT_ROOT", "DANGO_LOG_LEVEL")
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    log_path = root / "child.log"
    # stdout and stderr share one file, as in launch_sync_subprocess
    with open(log_path, "w", encoding="utf-8") as handle:
        done = subprocess.run(
            [sys.executable, "-c", _SHIM, mode, ENV_CANARY, TOML_CANARY, DSN, payload],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            timeout=120,
            check=False,
        )
    done.stdout = log_path.read_text(encoding="utf-8")
    return done


@pytest.mark.unit
class TestSyncChildOutput:
    def test_sync_child_output_holds_no_secret(self, tmp_path: Path) -> None:
        _plant(tmp_path)
        done = _run_child(tmp_path, "error")

        assert done.returncode == 0, done.stdout
        _assert_clean(done.stdout)
        # still useful: the surrounding text survives
        for kept in ("printed ", "to stderr ", "rich ", "stdlib ", "split ", "no newline "):
            assert kept in done.stdout
        assert "connection failed" in done.stdout
        assert "[REDACTED]" in done.stdout
        assert "Traceback" in done.stdout
        # the result still ends the output as valid JSON (``dango remote sync`` parses it)
        result = json.loads(done.stdout[done.stdout.rindex('{"record_id"') :])
        assert result["status"] == "failed"
        dango_log = (tmp_path / ".dango" / "logs" / "dango.log").read_text(encoding="utf-8")
        _assert_clean(dango_log)
        assert "manual_sync_failed" in dango_log

    def test_uncaught_traceback_holds_no_secret(self, tmp_path: Path) -> None:
        _plant(tmp_path)
        done = _run_child(tmp_path, "traceback")

        assert done.returncode != 0
        _assert_clean(done.stdout)
        assert "Traceback" in done.stdout
        assert "Fatal" in done.stdout
        assert "boom " in done.stdout
        assert "no newline " in done.stdout


@pytest.fixture
def log_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.delenv("DANGO_LOG_LEVEL", raising=False)
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    saved = structlog.get_config()
    _plant(tmp_path)
    configure_logging(log_dir=tmp_path / ".dango" / "logs", console_level="CRITICAL")
    try:
        yield tmp_path
    finally:
        close_file_handlers()
        root_logger.handlers[:] = handlers
        root_logger.setLevel(level)
        structlog.configure(**saved)
        structlog.contextvars.clear_contextvars()


def _records(root: Path) -> tuple[str, list[dict[str, Any]]]:
    text = (root / ".dango" / "logs" / "dango.log").read_text(encoding="utf-8")
    return text, [json.loads(line) for line in text.splitlines()]


@pytest.mark.unit
class TestDangoLog:
    def test_structlog_tracebacks_and_values_are_masked(self, log_project: Path) -> None:
        logger = get_logger("dango.test_redaction")
        try:
            raise RuntimeError(f"could not connect to {DSN} with {ENV_CANARY}")
        except RuntimeError as exc:
            logger.warning(
                "sync_failed",
                error=exc,
                detail={"nested": [f"value {TOML_CANARY}", (ENV_CANARY,)]},
                rows=12,
                ok=False,
                exc_info=True,
            )

        text, records = _records(log_project)
        _assert_clean(text)
        record = records[-1]
        assert record["event"] == "sync_failed"
        assert record["rows"] == 12 and record["ok"] is False
        assert "could not connect to postgresql://[REDACTED]@db.example/x" in record["exception"]
        assert "Traceback" in record["exception"]
        assert "could not connect" in record["error"]

    def test_stdlib_records_are_masked(self, log_project: Path) -> None:
        logger = logging.getLogger("some.library")
        try:
            raise ValueError(f"bad {ENV_CANARY}")
        except ValueError:
            logger.exception("request %s failed", DSN, stack_info=True)
        logger.error(RuntimeError(f"object message {TOML_CANARY}"))

        text, records = _records(log_project)
        _assert_clean(text)
        assert "request postgresql://[REDACTED]@db.example/x failed" == records[-2]["event"]
        assert "ValueError: bad [REDACTED]" in records[-2]["exception"]
        assert records[-1]["event"] == "object message [REDACTED]"

    def test_secret_added_after_setup_is_masked(self, log_project: Path) -> None:
        later = "canary-later-4410aa77"
        with open(log_project / ".env", "a", encoding="utf-8") as handle:
            handle.write(f"LATER_TOKEN={later}\n")
        get_logger("dango.test_redaction").warning("note", error=f"refused {later}")

        text, records = _records(log_project)
        assert later not in text
        assert records[-1]["error"] == "refused [REDACTED]"

    def test_patterns_apply_without_a_project_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DANGO_LOG_LEVEL", raising=False)
        root_logger = logging.getLogger()
        handlers, level = list(root_logger.handlers), root_logger.level
        saved = structlog.get_config()
        try:
            configure_logging(log_dir=tmp_path / "elsewhere", console_level="CRITICAL")
            get_logger("dango.test_redaction").warning("note", error=f"to {DSN}")
            text = (tmp_path / "elsewhere" / "dango.log").read_text(encoding="utf-8")
        finally:
            close_file_handlers()
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)
            structlog.configure(**saved)
            structlog.contextvars.clear_contextvars()
        assert URL_CANARY not in text
        assert "db.example" in text


@pytest.fixture
def mcp_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _plant(tmp_path)
    monkeypatch.setattr(mcp_operations, "_get_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        "dango.visualization.metabase.refresh_metabase_connection",
        lambda project_root: (False, "not running", None),
    )
    return tmp_path


@pytest.mark.unit
class TestMcpRunTransform:
    def test_output_and_node_messages_are_masked(
        self, mcp_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # each secret straddles a length cut: the output tail (20 000) and a node message (2 000)
        tail = "t" * (20000 - 10)
        output = f"Database Error {DSN} \x1b[31m{TOML_CANARY}\x1b[0m {ENV_CANARY}{tail}"
        message = "m" * 1990 + ENV_CANARY

        def fake_dbt(project_root: Path, select: Any, full_refresh: Any) -> tuple[bool, str]:
            target = project_root / "dbt" / "target"
            target.mkdir(parents=True, exist_ok=True)
            path = target / "run_results.json"
            node = {"unique_id": "model.p.a", "status": "error", "message": message}
            path.write_text(json.dumps({"results": [node]}), encoding="utf-8")
            fresh = time.time() + 5
            os.utime(path, (fresh, fresh))
            return (False, output)

        monkeypatch.setattr("dango.transformation.run_dbt_models", fake_dbt)

        response = mcp_operations.run_transform()

        dumped = json.dumps(response)
        _assert_clean(dumped)
        assert ENV_CANARY[:10] not in dumped
        assert ENV_CANARY[-10:] not in dumped
        assert response["status"] == "failed"
        assert response["output"].endswith(tail)
        assert response["results"]["failed"][0]["message"].startswith("mmm")

    def test_plain_output_is_unchanged(
        self, mcp_project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = "1 of 1 OK created sql table model main.a .... [OK in 0.04s]\nDone. PASS=1\n"
        monkeypatch.setattr("dango.transformation.run_dbt_models", lambda *a, **k: (True, output))

        assert mcp_operations.run_transform()["output"] == output
