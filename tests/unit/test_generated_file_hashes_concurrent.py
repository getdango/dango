"""tests/unit/test_generated_file_hashes_concurrent.py

Two syncs recording generated-file hashes at the same moment keep each other's records.
"""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from dango.utils import generated_file_hashes as hashes


def _staging_file(root: Path, name: str) -> Path:
    path = root / "dbt" / "models" / "staging" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"name: {name}\n", encoding="utf-8")
    return path


@pytest.mark.unit
def test_a_record_made_while_another_is_being_made_is_kept(tmp_path: Path) -> None:
    """Writer A has read the records when writer B records its file; A then saves."""
    first = _staging_file(tmp_path, "sources_a.yml")
    second = _staging_file(tmp_path, "sources_b.yml")
    real_read = hashes._read_records
    a_has_read = threading.Event()
    b_is_done = threading.Event()
    a_thread = threading.current_thread()

    def slow_read(project_root: Path) -> dict[str, str]:
        records = real_read(project_root)
        if threading.current_thread() is a_thread:
            a_has_read.set()
            b_is_done.wait(timeout=1.5)  # writer B gets this long to finish
        return records

    def writer_b() -> None:
        a_has_read.wait(timeout=5)
        hashes.record_current(tmp_path, second)
        b_is_done.set()

    b = threading.Thread(target=writer_b)
    b.start()
    with patch.object(hashes, "_read_records", slow_read):
        assert hashes.record_current(tmp_path, first)
    b_is_done.set()
    b.join()

    assert hashes.is_unmodified(tmp_path, first)
    assert hashes.is_unmodified(tmp_path, second)
