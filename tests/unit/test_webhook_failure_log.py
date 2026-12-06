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
