"""tests/unit/test_metabase_yaml_error_no_secret.py

A typo in ``.dango/metabase.yml`` on the line holding the admin password: the error that backup,
restore and upgrade raise (or the server-side sanitizer prints) names where the problem is, never
the line itself, since PyYAML's message quotes it.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dango.platform.cloud.ssh import CommandResult

pytestmark = pytest.mark.unit

_SECRET = "hunter2-Secret-Value"
#: An unclosed quote on the password line: PyYAML quotes that line in its message.
_BROKEN = (
    f'site_url: http://localhost:3000\nadmin:\n  email: a@example.com\n  password: "{_SECRET}\n'
)


def test_the_yaml_error_names_the_place_not_the_line() -> None:
    import yaml

    from dango.platform.cloud.backup import _sanitized_metabase_yaml_text

    with pytest.raises(yaml.YAMLError) as original:
        yaml.safe_load(_BROKEN)
    assert _SECRET in str(original.value)  # what PyYAML itself would have shown

    with pytest.raises(ValueError, match="invalid Metabase config") as raised:
        _sanitized_metabase_yaml_text(_BROKEN)
    assert _SECRET not in str(raised.value)
    assert "line" in str(raised.value)


def test_a_file_read_error_still_says_invalid_metabase_config(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import _sanitized_metabase_yaml

    source = tmp_path / "metabase.yml"
    source.write_text(_BROKEN, encoding="utf-8")
    with pytest.raises(ValueError, match="invalid Metabase config") as raised:
        _sanitized_metabase_yaml(source)
    assert _SECRET not in str(raised.value)


def test_the_server_side_sanitizer_prints_no_config_text(tmp_path: Path) -> None:
    from dango.platform.cloud.backup import _sanitize_remote_metabase_yaml

    ssh = MagicMock()
    ssh.exec_command.return_value = CommandResult(stdout="", stderr="", exit_code=1)
    source = tmp_path / "metabase.yml"
    source.write_text(_BROKEN, encoding="utf-8")
    destination = tmp_path / "out" / "metabase.yml"
    warning = _sanitize_remote_metabase_yaml(ssh, str(source), str(destination))
    assert warning and _SECRET not in warning

    argv = shlex.split(ssh.exec_command.call_args.args[0])
    script = argv[argv.index("-c") + 1]
    done = subprocess.run(
        [sys.executable, "-c", script, str(source), str(destination)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 1
    assert _SECRET not in done.stdout + done.stderr, done.stderr
    assert "line" in done.stderr, done.stderr
    assert not destination.exists()
