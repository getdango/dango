"""tests/unit/test_log_redaction_oauth_watcher.py

Dango's OAuth records are not treated as secrets, and the file watcher's output is masked.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import structlog

from dango.cli.commands import mcp_debug
from dango.logging import close_file_handlers, configure_logging, get_logger
from dango.oauth.storage import OAuthCredential, OAuthStorage
from dango.platform.local import watcher_runner
from dango.utils.redact import load_secret_values, redact_text

CLIENT_SECRET = "canary-client-secret-71aa"
REFRESH_TOKEN = "canary-refresh-token-82bb"
APP_SECRET = "canary-app-secret-93cc"
ACCESS_TOKEN = "canary-access-token-04dd"
PRIVATE_KEY = "canary-private-key-line-15ee"
SECRETS = [CLIENT_SECRET, REFRESH_TOKEN, APP_SECRET, ACCESS_TOKEN, PRIVATE_KEY]

# Ordinary words that appear in the records Dango writes and in Google's public key fields.
ORDINARY = (
    "google_sheets from sheets.googleapis.com: facebook_ads and google_analytics, "
    "a service_account via https://accounts.google.com/o/oauth2/auth and "
    "https://oauth2.googleapis.com/token with "
    "https://www.googleapis.com/oauth2/v1/certs, scope "
    "https://www.googleapis.com/auth/spreadsheets.readonly"
)


def _save(storage: OAuthStorage, source: str, provider: str, **fields: Any) -> None:
    credential = OAuthCredential(
        source_type=source,
        provider=provider,
        identifier="person@example.com",
        account_info="A Person (person@example.com)",
        created_at=datetime.now(tz=timezone.utc),
        **fields,
    )
    assert storage.save(credential)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A secrets.toml written by Dango's own OAuth storage, for the three layouts."""
    storage = OAuthStorage(tmp_path)
    _save(
        storage,
        "google_sheets",
        "google",
        credentials={
            "client_id": "123.apps.example",
            "client_secret": CLIENT_SECRET,
            "refresh_token": REFRESH_TOKEN,
        },
        metadata={"scopes": ["https://www.googleapis.com/auth/spreadsheets.readonly"]},
    )
    _save(
        storage,
        "facebook_ads",
        "facebook_ads",
        credentials={"access_token": ACCESS_TOKEN, "account_id": "998877665544"},
        metadata={"app_id": "55443322", "app_secret": APP_SECRET},
    )
    _save(
        storage,
        "google_analytics",
        "google_service_account",
        credentials={
            "type": "service_account",
            "project_id": "my-gcp-project",
            "private_key": PRIVATE_KEY,
            "client_email": "robot@my-gcp-project.example",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "client_x509_cert_url": "https://www.googleapis.com/robot/v1/metadata/x509/robot",
            "universe_domain": "googleapis.com",
        },
        metadata={"auth_method": "service_account", "project_id": "my-gcp-project"},
    )
    (tmp_path / ".dango" / "logs").mkdir(parents=True)
    return tmp_path


@pytest.fixture
def logging_to(project: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.delenv("DANGO_LOG_LEVEL", raising=False)
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    saved = structlog.get_config()
    configure_logging(log_dir=project / ".dango" / "logs", console_level="CRITICAL")
    try:
        yield project
    finally:
        close_file_handlers()
        root_logger.handlers[:] = handlers
        root_logger.setLevel(level)
        structlog.configure(**saved)
        structlog.contextvars.clear_contextvars()


@pytest.mark.unit
class TestBookkeepingIsNotSecret:
    def test_those_field_names_stay_secret_outside_a_service_account_key(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".dlt").mkdir()
        (tmp_path / ".dlt" / "secrets.toml").write_text(
            '[sources.custom]\ntype = "canary-type-value"\ntoken_uri = "canary-uri-value"\n',
            encoding="utf-8",
        )

        assert load_secret_values(tmp_path) == {"canary-type-value", "canary-uri-value"}

    def test_ordinary_words_survive_and_credentials_do_not(self, project: Path) -> None:
        values = load_secret_values(project)

        assert redact_text(ORDINARY, values) == ORDINARY
        for secret in SECRETS:
            assert secret in values
        # account data held with the credentials is still masked, as before
        assert {"998877665544", "my-gcp-project", "robot@my-gcp-project.example"} <= values

    def test_source_name_stays_in_dango_log_and_get_logs(
        self, logging_to: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        get_logger("dango.test_oauth").warning(
            "sync_note", source="google_sheets", error=f"{ORDINARY} {' '.join(SECRETS)}"
        )

        text = (logging_to / ".dango" / "logs" / "dango.log").read_text(encoding="utf-8")
        for secret in SECRETS:
            assert secret not in text
        record = json.loads(text.splitlines()[-1])
        assert record["source"] == "google_sheets"
        assert record["error"].startswith(ORDINARY)
        monkeypatch.setattr(mcp_debug, "_get_project_root", lambda: logging_to)
        found = mcp_debug.get_logs(log="dango", source="google_sheets")
        assert [entry["source"] for entry in found["entries"]] == ["google_sheets"]


_SHIM = textwrap.dedent(
    """
    import logging, sys

    import dango.config
    from dango.platform.local import watcher_runner

    message = sys.argv[2]

    class Loader:
        def __init__(self, root):
            pass

        def load_config(self):
            print("loading google_sheets " + message)
            logging.getLogger("lib").error("stdlib %s", message)
            sys.stderr.write("raw " + message + "\\n")
            raise RuntimeError(message)

    dango.config.ConfigLoader = Loader
    sys.argv = ["watcher_runner.py", sys.argv[1]]
    watcher_runner.main()
    """
)


@pytest.mark.unit
class TestWatcherOutput:
    def test_the_watcher_process_output_is_masked(self, project: Path) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("DANGO_PROJECT_ROOT", "DANGO_LOG_LEVEL")
        }
        env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
        log_path = project / "watcher.log"
        with open(log_path, "w", encoding="utf-8") as handle:
            done = subprocess.run(
                [sys.executable, "-c", _SHIM, str(project), " ".join(SECRETS)],
                cwd=str(project),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                timeout=120,
                check=False,
            )
        text = log_path.read_text(encoding="utf-8")

        assert done.returncode == 1, text
        for secret in SECRETS:
            assert secret not in text
        for kept in ("loading google_sheets ", "stdlib ", "raw ", "Failed to load config: "):
            assert kept in text

    @pytest.mark.parametrize("command", ["sync", "validate", "dbt"])
    def test_a_failed_command_is_masked_before_it_is_cut(
        self,
        project: Path,
        command: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        stderr = "e" * 490 + REFRESH_TOKEN + " tail"
        monkeypatch.setattr(
            watcher_runner.subprocess,
            "run",
            lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, "", stderr),
        )
        monkeypatch.setattr(  # the sync command runs under the watcher's time limit
            watcher_runner,
            "_run_with_limit",
            lambda root, cmd, env: subprocess.CompletedProcess(cmd, 1, "", stderr),
        )
        (project / "dbt").mkdir()
        run = {
            "sync": watcher_runner.run_sync_command,
            "validate": watcher_runner.run_validate_command,
            "dbt": watcher_runner.run_dbt_command,
        }[command]

        assert run(project) is False

        out = capsys.readouterr().out
        assert "Error: " + "e" * 490 + "[REDACTED]" in out
        assert REFRESH_TOKEN[:10] not in out
