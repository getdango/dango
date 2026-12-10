"""tests/unit/test_watcher_pattern_semantics.py

The watcher decides "is this file part of the source" the way the loader does: a pattern with a
folder part or ``**`` is read from the watched folder (``**`` is any number of folders, none
included), and a pattern with no folder part matches the file name at any depth.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from dango.ingestion.file_listing import list_source_files
from dango.platform.local.watcher import DebouncedFileHandler

pytestmark = pytest.mark.unit

_FILES = [
    "a.csv",
    "b.txt",
    "sub/c.csv",
    "sub/deep/d.csv",
    "other/sub/e.csv",
    ".hidden/f.csv",
    "sub/.cache/g.csv",
    "~$lock.csv",
]


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    for rel in _FILES:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n1\n", encoding="utf-8")
    return root


@pytest.fixture
def handler() -> Iterator[DebouncedFileHandler]:
    made = DebouncedFileHandler(lambda files: None, debounce_seconds=3600)
    yield made
    made.cancel_timer()


def _decide(handler: DebouncedFileHandler, root: Path, pattern: str) -> set[str]:
    handler.watch_patterns = {pattern}
    handler.add_root(root)
    return {rel for rel in _FILES if handler._should_process_file(str(root / rel))}


def test_double_star_reaches_the_root_and_nested_folders(
    handler: DebouncedFileHandler, tree: Path
) -> None:
    assert _decide(handler, tree, "**/*.csv") == {
        "a.csv",
        "sub/c.csv",
        "sub/deep/d.csv",
        "other/sub/e.csv",
    }


def test_a_folder_part_is_read_from_the_watched_folder(
    handler: DebouncedFileHandler, tree: Path
) -> None:
    assert _decide(handler, tree, "sub/*.csv") == {"sub/c.csv"}
    assert _decide(handler, tree, "sub/**/*.csv") == {"sub/c.csv", "sub/deep/d.csv"}


def test_a_name_pattern_still_matches_at_any_depth(
    handler: DebouncedFileHandler, tree: Path
) -> None:
    assert _decide(handler, tree, "*.csv") == {
        "a.csv",
        "sub/c.csv",
        "sub/deep/d.csv",
        "other/sub/e.csv",
    }


@pytest.mark.parametrize("pattern", ["**/*.csv", "sub/*.csv", "sub/**/*.csv", "**", "**/*"])
def test_the_watcher_and_the_loader_agree(
    handler: DebouncedFileHandler, tree: Path, pattern: str
) -> None:
    loaded = {
        str(Path(p).relative_to(tree)).replace("\\", "/")
        for p in list_source_files(tree, pattern, {".csv", ".txt"}).files
    }
    assert _decide(handler, tree, pattern) == loaded
