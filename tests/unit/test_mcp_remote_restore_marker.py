"""tests/unit/test_mcp_remote_restore_marker.py

N5: the MCP remote_status tool says what `dango remote status` says about an unfinished server
restore (its marker refuses every server sync until a restore completes).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from dango.cli.commands import mcp_remote
from dango.platform.cloud.server_status import ServerStatus
from tests.unit.test_mcp_remote import FakeSSH, _res, deployed, root  # noqa: F401

pytestmark = pytest.mark.unit


def _status() -> Any:
    with patch(
        "dango.platform.cloud.server_status.collect_server_status", return_value=ServerStatus()
    ):
        return mcp_remote.remote_status()


def test_remote_status_names_an_unfinished_restore(deployed: Any) -> None:  # noqa: F811
    marker = json.dumps({"archive": "/srv/dango/backups/deploy/b.tar.gz", "server": True})

    def answer(cmd: str) -> SimpleNamespace:
        if "restore_incomplete.json" in cmd:
            return _res(stdout=f"DANGO-RESTORE-UNFINISHED\n{marker}")
        return _res()

    deployed.ssh = FakeSSH(answer)
    text = _status()["restore_unfinished"]
    assert "A restore of this server (from /srv/dango/backups/deploy/b.tar.gz)" in text
    assert "Syncs on the server are refused" in text


def test_remote_status_without_a_marker_has_no_restore_field(deployed: Any) -> None:  # noqa: F811
    assert "restore_unfinished" not in _status()
