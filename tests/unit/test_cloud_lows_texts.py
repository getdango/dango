"""tests/unit/test_cloud_lows_texts.py

Texts from the 1.0.15 live cloud run (L-1..L-5): each sentence must be true.
"""

from __future__ import annotations

import io

from rich.console import Console

from dango.cli.commands import remote_backup


def test_restore_hint_uses_key_equals_value(monkeypatch):
    """L-4: `remote env set` takes ONE KEY=VALUE argument, so the hint must show that."""
    buffer = io.StringIO()
    monkeypatch.setattr(remote_backup, "console", Console(file=buffer, width=200))
    remote_backup._print_post_restore_credential_guidance()
    out = buffer.getvalue()
    assert "dango remote env set KEY=VALUE" in out
    assert "KEY VALUE" not in out
