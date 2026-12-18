"""tests/unit/test_file_discovery_parity.py

The upload page's file list and the source wizard's date check find a source's files the way the
loader does (``file_listing``): ``**`` reaches the folder itself and every level below, hidden
folders and Excel lock files are left out.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from dango.cli import date_format_prompt
from dango.ingestion.csv_loader import SUPPORTED_READ_FUNCTIONS
from dango.ingestion.file_listing import list_source_files

pytestmark = pytest.mark.unit

_FILES = ["a.csv", "sub/b.csv", "sub/deep/c.csv", ".hidden/d.csv", "~$lock.csv", "notes.txt"]


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    root = tmp_path / "proj" / "data"
    for rel in _FILES:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("id,day\n1,2024-01-02\n", encoding="utf-8")
    return root


def _names(paths: Any, root: Path) -> set[str]:
    return {os.path.relpath(str(p), root).replace("\\", "/") for p in paths}


@pytest.mark.parametrize("pattern", ["**/*.csv", "*.csv", "*/*.csv", "**"])
def test_date_check_samples_the_files_the_loader_picks(folder: Path, pattern: str) -> None:
    seen: list[str] = []

    def record(conn: Any, path: str, *args: Any, **kwargs: Any) -> list[Any]:
        seen.append(path)
        return []

    with patch.object(date_format_prompt, "scan_file", record):
        date_format_prompt.find_date_columns(folder, pattern)
    loaded = list_source_files(folder, pattern, SUPPORTED_READ_FUNCTIONS).files
    expected = {p for p in loaded if Path(p).suffix.lower() == ".csv"}
    assert _names(seen, folder) == _names(expected, folder)


@pytest.mark.parametrize("pattern", ["**/*.csv", "*.csv", "*/*.csv", "**"])
def test_upload_page_lists_the_files_the_loader_picks(
    folder: Path, tmp_path: Path, pattern: str
) -> None:
    from dango.web.routes import upload

    project = folder.parent
    sources = project / ".dango" / "sources.yml"
    sources.parent.mkdir(parents=True)
    sources.write_text(
        yaml.safe_dump(
            {
                "sources": [
                    {
                        "name": "s",
                        "type": "csv",
                        "csv": {"directory": "data", "file_pattern": pattern},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with (
        patch.object(upload, "get_project_root", return_value=project),
        patch.object(upload, "get_duckdb_path", return_value=tmp_path / "none.duckdb"),
    ):
        result = asyncio.run(upload.get_csv_files("s", user=MagicMock()))
    listing = list_source_files(folder, pattern, SUPPORTED_READ_FUNCTIONS)
    expected = [*listing.files, *listing.kept, *listing.duplicates]
    assert _names((f["path"] for f in result["files"]), folder) == _names(expected, folder)
