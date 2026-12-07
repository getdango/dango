"""tests/unit/test_scheduled_backup_state_files.py

The scheduled backup's health file and first-run marker survive a write cut off by a full disk.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]


def _write_with_full_disk(tmp_path: Path, call: str) -> subprocess.CompletedProcess[str]:
    """Run *call* in a child whose files cannot grow past 40 bytes (a full disk).

    ``RLIMIT_FSIZE`` makes a write past the limit fail with EFBIG, as a real full disk fails
    with ENOSPC: the write stops part-way through the file.
    """
    script = textwrap.dedent(
        f"""
        import resource, signal
        from pathlib import Path
        from unittest.mock import patch
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        from dango.platform.cloud import scheduled_backup as sb
        resource.setrlimit(resource.RLIMIT_FSIZE, (40, 40))
        with patch.object(sb, "HEALTH_FILE", Path({str(tmp_path / "health.json")!r})), \\
                patch.object(sb, "MARKER_FILE", Path({str(tmp_path / "marker")!r})), \\
                patch.object(sb, "_warn_spaces_reuse", lambda *a: None):
            try:
                {call}
            except OSError as exc:
                print("write failed:", type(exc).__name__)
        """
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env={"PYTHONPATH": str(REPO), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


GOOD_HEALTH = {
    "last_run": "2026-01-01T02:00:00+00:00",
    "last_success": "2026-01-01T02:00:00+00:00",
    "last_error": None,
    "consecutive_failures": 0,
}


def test_a_health_write_cut_off_by_a_full_disk_keeps_the_previous_status(
    tmp_path: Path,
) -> None:
    health = tmp_path / "health.json"
    health.write_text(json.dumps(GOOD_HEALTH), encoding="utf-8")

    run = _write_with_full_disk(tmp_path, 'sb._write_health_status(False, "x" * 500)')

    assert run.returncode == 0, run.stderr
    assert "write failed" in run.stdout, "the full disk did not stop the write"
    assert json.loads(health.read_text(encoding="utf-8")) == GOOD_HEALTH
    assert sorted(p.name for p in tmp_path.iterdir()) == ["health.json"], "a temp file was left"


def test_a_marker_write_cut_off_by_a_full_disk_leaves_no_partial_marker(tmp_path: Path) -> None:
    run = _write_with_full_disk(
        tmp_path, 'sb._check_spaces_reuse({"bucket": "b", "region": "nyc3"}, 7, 4, 0)'
    )

    assert run.returncode == 0, run.stderr
    marker = tmp_path / "marker"
    if marker.exists():  # the marker JSON is about 60 bytes, so the write must have failed
        pytest.fail(f"a partial marker was left: {marker.read_bytes()!r}")
    assert list(tmp_path.iterdir()) == [], "a temp file was left"


def test_the_health_file_is_replaced_never_rewritten_in_place(tmp_path: Path) -> None:
    """A kill during the write must find either the old file or the new one, never half."""
    from dango.platform.cloud import scheduled_backup as sb

    health = tmp_path / "health.json"
    health.write_text(json.dumps(GOOD_HEALTH), encoding="utf-8")
    before = health.stat().st_ino
    with patch.object(sb, "HEALTH_FILE", health):
        sb._write_health_status(success=False, error="disk full")
    assert health.stat().st_ino != before
    data = json.loads(health.read_text(encoding="utf-8"))
    assert data["last_success"] == GOOD_HEALTH["last_success"]
    assert data["consecutive_failures"] == 1
    assert oct(health.stat().st_mode & 0o777) == "0o644"


def test_an_empty_marker_changes_nothing_and_is_rewritten(tmp_path: Path) -> None:
    """Nothing reads the marker: the first-run test reads the health file's last success."""
    from dango.platform.cloud import scheduled_backup as sb

    marker = tmp_path / "marker"
    marker.write_text("", encoding="utf-8")
    health = tmp_path / "health.json"
    health.write_text(json.dumps(GOOD_HEALTH), encoding="utf-8")
    with (
        patch.object(sb, "MARKER_FILE", marker),
        patch.object(sb, "HEALTH_FILE", health),
        patch.object(sb, "_make_spaces_client") as client,
    ):
        sb._check_spaces_reuse({"bucket": "b", "region": "nyc3"}, 7, 4, 0)
    client.assert_not_called()  # not treated as a first run, so Spaces is not listed
    assert json.loads(marker.read_text(encoding="utf-8"))["initialized"] is True


def test_an_empty_health_file_counts_as_a_first_run(tmp_path: Path) -> None:
    """What a cut-off health write used to cause: the history is lost and the reuse check
    runs again, so the atomic write matters for the health file."""
    from dango.platform.cloud import scheduled_backup as sb

    health = tmp_path / "health.json"
    health.write_text("", encoding="utf-8")
    with patch.object(sb, "HEALTH_FILE", health):
        sb._write_health_status(success=False, error="boom")
    data = json.loads(health.read_text(encoding="utf-8"))
    assert data["last_success"] is None
    assert data["consecutive_failures"] == 1
