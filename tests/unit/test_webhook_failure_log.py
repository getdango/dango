"""tests/unit/test_webhook_failure_log.py

A webhook that cannot be reached is logged as one short line (error type), without a traceback or the webhook URL.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from dango.platform.notifications import webhook as wh

pytestmark = pytest.mark.unit

URL_SECRET = "T000/B000/URLSECRETCANARY"


class _FailingClient:
    """Stands in for httpx.AsyncClient; every post raises *error*."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def __call__(self, *args: Any, **kwargs: Any) -> _FailingClient:
        return self

    async def __aenter__(self) -> _FailingClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def post(self, *args: Any, **kwargs: Any) -> Any:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("All connection attempts failed"), ValueError("unexpected")],
    ids=["transport", "other"],
)
def test_failed_delivery_logs_the_error_type_only(error: Exception) -> None:
    config = wh.NotificationConfig(
        webhooks=[wh.WebhookConfig(name="team", url=f"https://hooks.example.com/{URL_SECRET}")],
        on_failure=True,
    )
    logger = MagicMock()
    with (
        patch.object(wh, "logger", logger),
        patch.object(wh, "_RETRY_DELAYS", [0, 0, 0]),
        patch.object(wh.httpx, "AsyncClient", _FailingClient(error)),
    ):
        asyncio.run(
            wh.WebhookSender(config).send(event_type=wh.EventType.SYNC_FAILED, schedule_name="s")
        )
    warnings = logger.warning.call_args_list
    assert warnings, "the failed delivery was not logged"
    for call in warnings:
        assert "exc_info" not in call.kwargs, call
        assert URL_SECRET not in repr(call), call
    assert any(c.kwargs.get("error_type") == type(error).__name__ for c in warnings)


def _closed_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_dango_sync_notification_to_an_unreachable_webhook_logs_one_short_line(
    tmp_path: Any, capsys: Any
) -> None:
    """The path ``dango sync`` takes: real config file, real httpx, a closed loopback port."""
    from dango.utils import post_sync

    url = f"http://127.0.0.1:{_closed_port()}/{URL_SECRET}"
    (tmp_path / ".dango").mkdir()
    (tmp_path / ".dango" / "schedules.yml").write_text(
        f"notifications:\n  on_failure: true\n  webhooks:\n  - name: team\n    url: {url}\n",
        encoding="utf-8",
    )
    logger = MagicMock()
    with patch.object(post_sync, "logger", logger):
        post_sync._send_sync_notification(
            tmp_path, ["people"], {"failed_count": 1, "failed_sources": [{"name": "people"}]}
        )
    warnings = logger.warning.call_args_list
    assert [c.args[0] for c in warnings] == ["webhook_delivery_error"], warnings
    assert "exc_info" not in warnings[0].kwargs
    assert warnings[0].kwargs.get("error_type") == "ConnectError"
    assert URL_SECRET not in repr(logger.mock_calls)
    printed = capsys.readouterr()
    assert "Traceback" not in printed.out + printed.err


def test_cli_webhook_test_with_an_invalid_url_prints_one_line(tmp_path: Any) -> None:
    """httpx raises InvalidURL (not an HTTPError) before it connects: no traceback."""
    from click.testing import CliRunner

    from dango.cli.main import cli
    from tests.unit.test_cli_schedule_webhook import _setup_project, _write_schedules_yaml

    root = _setup_project(tmp_path)
    url = "http://host:notaport/hook"
    _write_schedules_yaml(root, {"notifications": {"webhooks": [{"name": "team", "url": url}]}})
    with patch("dango.cli.utils.find_project_root", return_value=root):
        result = CliRunner().invoke(cli, ["schedule", "webhook", "test", "team"])
    assert result.exception is None, result.exception
    assert "Traceback" not in result.output
    assert "Error:" in result.output and "Invalid port" in result.output
