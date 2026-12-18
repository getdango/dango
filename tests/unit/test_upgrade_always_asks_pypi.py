"""tests/unit/test_upgrade_always_asks_pypi.py

`dango upgrade` without --version asks PyPI every time; the version cache is only for the passive
update notice.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from dango.cli.commands.upgrade import get_latest_version_cached
from dango.cli.main import cli

_PYPI = "dango.platform.cloud.server_status.check_latest_pypi_version"


def _write_cache(root: Path, version: str | None, age: timedelta) -> Path:
    path = root / ".dango" / "state" / "version_check.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = (datetime.now(timezone.utc) - age).isoformat()
    path.write_text(json.dumps({"version": version, "checked_at": stamp}), encoding="utf-8")
    return path


@pytest.mark.unit
class TestForceRefresh:
    def test_passive_lookup_still_uses_a_fresh_cache(self, tmp_path: Path) -> None:
        _write_cache(tmp_path, "1.0.14", timedelta(hours=20))
        with patch(_PYPI) as pypi:
            assert get_latest_version_cached(tmp_path) == "1.0.14"
        pypi.assert_not_called()

    def test_forced_lookup_ignores_the_cache_and_refreshes_it(self, tmp_path: Path) -> None:
        cache = _write_cache(tmp_path, "1.0.14", timedelta(hours=20))
        with patch(_PYPI, return_value="1.0.99") as pypi:
            assert get_latest_version_cached(tmp_path, force_refresh=True) == "1.0.99"
        pypi.assert_called_once()
        assert json.loads(cache.read_text(encoding="utf-8"))["version"] == "1.0.99"

    def test_forced_lookup_ignores_a_cached_failure(self, tmp_path: Path) -> None:
        _write_cache(tmp_path, None, timedelta(minutes=1))
        with patch(_PYPI, return_value="1.0.99") as pypi:
            assert get_latest_version_cached(tmp_path, force_refresh=True) == "1.0.99"
        pypi.assert_called_once()

    def test_failed_forced_lookup_keeps_the_good_cache(self, tmp_path: Path) -> None:
        cache = _write_cache(tmp_path, "1.0.14", timedelta(hours=20))
        with patch(_PYPI, return_value=None):
            assert get_latest_version_cached(tmp_path, force_refresh=True) is None
        assert json.loads(cache.read_text(encoding="utf-8"))["version"] == "1.0.14"


def _invoke_upgrade(root: Path, latest: str | None, current: str = "1.0.14") -> str:
    """Run `dango upgrade --yes`; stops at the pip pre-flight, which is made to fail."""
    with (
        patch("dango.cli.utils.require_project_context", return_value=root),
        patch("dango.__version__", current),
        patch(_PYPI, return_value=latest) as pypi,
        patch("dango.cli.commands.upgrade.subprocess.run", side_effect=FileNotFoundError),
    ):
        result = CliRunner().invoke(cli, ["upgrade", "--yes"])
    assert pypi.call_count == 1
    return re.sub(r"\x1b\[[0-9;]*m", "", result.output)


@pytest.mark.unit
class TestUpgradeCommand:
    def test_release_day_after_a_recent_cache_offers_the_new_version(self, tmp_path: Path) -> None:
        _write_cache(tmp_path, "1.0.14", timedelta(hours=20))
        output = _invoke_upgrade(tmp_path, "1.0.99")
        assert "Already at version" not in output
        assert "1.0.99" in output

    def test_failed_lookup_says_so_and_never_says_up_to_date(self, tmp_path: Path) -> None:
        _write_cache(tmp_path, "1.0.14", timedelta(hours=20))
        output = _invoke_upgrade(tmp_path, None)
        assert "Could not determine latest version" in output
        assert "Already at version" not in output

    def test_failed_lookup_is_not_replayed_from_a_negative_cache(self, tmp_path: Path) -> None:
        _write_cache(tmp_path, None, timedelta(minutes=1))
        output = _invoke_upgrade(tmp_path, "1.0.99")
        assert "1.0.99" in output
