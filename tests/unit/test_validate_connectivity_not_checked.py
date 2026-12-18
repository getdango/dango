"""tests/unit/test_validate_connectivity_not_checked.py

`dango validate` shows an OAuth source whose provider could not be reached as a warning
(not checked), never as "API connection OK".
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from dango.cli.validate import ProjectValidator
from dango.oauth.validation import TokenValidationResult


def _result(valid: bool, error_code: str | None, message: str = "m") -> TokenValidationResult:
    return TokenValidationResult(
        source_type="google_sheets",
        provider="google",
        valid=valid,
        message=message,
        account_info="me@example.com",
        error_code=error_code,
    )


def _connectivity(tmp_path: Path, result: TokenValidationResult) -> tuple[str, str]:
    validator = ProjectValidator(tmp_path)
    with patch("dango.oauth.validation.validate_all_tokens", return_value=[result]):
        validator._check_source_connectivity()
    (found,) = validator.results
    return found.status, found.message


@pytest.mark.unit
class TestConnectivityResult:
    def test_reached_provider_is_a_pass(self, tmp_path: Path) -> None:
        status, message = _connectivity(tmp_path, _result(True, None))
        assert status == "pass"
        assert "API connection OK" in message

    def test_unreachable_provider_is_a_warning_not_a_pass(self, tmp_path: Path) -> None:
        status, message = _connectivity(tmp_path, _result(True, "network_error"))
        assert status == "warn"
        assert "not checked" in message
        assert "could not reach" in message
        assert "API connection OK" not in message

    def test_provider_server_error_is_a_warning_not_a_pass(self, tmp_path: Path) -> None:
        status, message = _connectivity(tmp_path, _result(True, "server_error"))
        assert status == "warn"
        assert "not checked" in message
        assert "API connection OK" not in message

    def test_rejected_credential_still_fails(self, tmp_path: Path) -> None:
        status, message = _connectivity(tmp_path, _result(False, "revoked", "Token revoked"))
        assert status == "fail"
        assert "Token revoked" in message
