"""tests/unit/test_generated_file_restored_version.py

A generated file put back from a backup still counts as Dango's when its bytes are a version Dango wrote.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dango.transformation.sources_file import _WHY, SchemaFiles, list_new_tables
from dango.utils.generated_file_hashes import SIDECAR_NAME, is_unmodified, record_current

pytestmark = pytest.mark.unit

HEADER = "version: 2\nsources:\n  - name: ev\n    schema: raw_ev\n    tables:\n"
V1 = HEADER + "      - name: events\n"
V2 = V1 + "      - name: extra\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "dbt" / "models" / "staging").mkdir(parents=True)
    return tmp_path


def _sources_file(root: Path) -> Path:
    return root / "dbt" / "models" / "staging" / "sources_ev.yml"


def _write_as_dango(root: Path, path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    assert record_current(root, path, ignore_line_endings=True)


def test_a_restored_earlier_version_counts_as_unmodified(root: Path) -> None:
    path = _sources_file(root)
    _write_as_dango(root, path, V1)
    _write_as_dango(root, path, V2)

    path.write_text(V1, encoding="utf-8")  # a backup restore puts the older bytes back

    assert is_unmodified(root, path, ignore_line_endings=True)


def test_a_user_edit_still_counts_as_modified(root: Path) -> None:
    path = _sources_file(root)
    _write_as_dango(root, path, V1)
    _write_as_dango(root, path, V2)

    path.write_text(V1 + "      - name: mine\n", encoding="utf-8")

    assert not is_unmodified(root, path, ignore_line_endings=True)


def test_an_earlier_version_of_another_file_does_not_count(root: Path) -> None:
    ours, other = _sources_file(root), root / "dbt" / "models" / "staging" / "sources_b.yml"
    _write_as_dango(root, other, V1)
    _write_as_dango(root, other, V2)
    _write_as_dango(root, ours, V2)

    ours.write_text(V1, encoding="utf-8")

    assert not is_unmodified(root, ours, ignore_line_endings=True)


def test_the_record_keeps_the_format_older_versions_read(root: Path) -> None:
    path = _sources_file(root)
    _write_as_dango(root, path, V1)
    _write_as_dango(root, path, V2)

    data = json.loads((root / ".dango" / "state" / SIDECAR_NAME).read_text(encoding="utf-8"))

    assert data["version"] == 1
    assert list(data["files"]) == ["dbt/models/staging/sources_ev.yml"]  # the current hash only


def test_the_earlier_versions_kept_per_file_are_bounded(root: Path) -> None:
    path = _sources_file(root)
    for i in range(60):
        _write_as_dango(root, path, V1 + f"# {i}\n")

    path.write_text(V1 + "# 59\n", encoding="utf-8")
    assert is_unmodified(root, path, ignore_line_endings=True)
    path.write_text(V1 + "# 0\n", encoding="utf-8")  # too old to be remembered
    assert not is_unmodified(root, path, ignore_line_endings=True)


def test_a_restored_sources_file_gets_the_new_table_appended(root: Path) -> None:
    path = _sources_file(root)
    _write_as_dango(root, path, V1)
    _write_as_dango(root, path, V2)
    path.write_text(V1, encoding="utf-8")  # restored from a backup made before `extra`

    listing = list_new_tables(
        SchemaFiles(root), "ev", path, ["events", "extra"], lambda names: HEADER + _entries(names)
    )

    assert listing.added == ["extra"], listing
    assert "name: extra" in path.read_text(encoding="utf-8")


def _entries(names: list[str]) -> str:
    return "".join(f"      - name: {n}\n" for n in names)


def test_the_edited_message_mentions_a_restored_backup() -> None:
    assert "backup" in _WHY["edited"]
    assert "edited" in _WHY["edited"]
