"""tests/unit/test_watcher_pattern_semantics.py

The watcher decides "is this file part of the source" the way the loader does: a pattern with a
folder part or ``**`` is read from the watched folder (``**`` is any number of folders, none
included), and a pattern with no folder part matches the file name at any depth.
"""

from __future__ import annotations

import os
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
    # from the watched folder, or from any folder below it (a source's folder is below it)
    assert _decide(handler, tree, "sub/*.csv") == {"sub/c.csv", "other/sub/e.csv"}
    assert _decide(handler, tree, "sub/**/*.csv") == {
        "sub/c.csv",
        "sub/deep/d.csv",
        "other/sub/e.csv",
    }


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
def test_the_watcher_accepts_every_file_the_loader_lists(
    handler: DebouncedFileHandler, tree: Path, pattern: str
) -> None:
    loaded = {
        str(Path(p).relative_to(tree)).replace("\\", "/")
        for p in list_source_files(tree, pattern, {".csv", ".txt"}).files
    }
    assert loaded <= _decide(handler, tree, pattern)  # the watcher may accept more, never less


def _decide_in_source_folder(
    handler: DebouncedFileHandler, uploads: Path, pattern: str, rels: list[str]
) -> set[str]:
    """Decide files under ``uploads/<source>`` with the watched folder being ``uploads``."""
    for rel in rels:
        target = uploads / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n1\n", encoding="utf-8")
    handler.watch_patterns = {pattern}
    handler.add_root(uploads)
    return {rel for rel in rels if handler._should_process_file(str(uploads / rel))}


_IN_SOURCE = ["sales/sub/x.csv", "sales/x.csv", "sales/sub/deep/x.csv", "sales/sub/x.txt"]


def test_a_folder_pattern_fires_inside_a_sources_folder(
    handler: DebouncedFileHandler, tmp_path: Path
) -> None:
    """The watched folder is data/uploads, the source's folder is below it."""
    found = _decide_in_source_folder(handler, tmp_path / "uploads", "sub/*.csv", _IN_SOURCE)
    assert found == {"sales/sub/x.csv"}


def test_a_double_star_name_pattern_fires_inside_a_sources_folder(
    handler: DebouncedFileHandler, tmp_path: Path
) -> None:
    found = _decide_in_source_folder(handler, tmp_path / "uploads", "**/x.csv", _IN_SOURCE)
    assert found == {"sales/sub/x.csv", "sales/x.csv", "sales/sub/deep/x.csv"}


def test_a_name_pattern_still_fires_at_depth_and_ignores_other_formats(
    handler: DebouncedFileHandler, tmp_path: Path
) -> None:
    found = _decide_in_source_folder(handler, tmp_path / "uploads", "*.csv", _IN_SOURCE)
    assert found == {"sales/sub/x.csv", "sales/x.csv", "sales/sub/deep/x.csv"}


def test_a_folder_name_is_compared_the_way_the_file_system_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dango.ingestion.file_listing import matches_pattern

    monkeypatch.setattr(os.path, "normcase", str)  # case-sensitive file systems
    assert not matches_pattern(("sub", "c.csv"), "Sub/*.csv")
    monkeypatch.setattr(os.path, "normcase", str.lower)  # what Windows does
    assert matches_pattern(("sub", "c.csv"), "Sub/*.csv")


@pytest.mark.parametrize(
    ("parts", "pattern", "expected"),
    [
        ((".hidden", "a.csv"), "**/*.csv", False),
        (("sub", ".cache", "g.csv"), "**/*.csv", False),
        (("sub", ".cache", "g.csv"), "sub/**/*.csv", False),
        ((".a.csv",), "*.csv", False),
        ((".a.csv",), ".*.csv", True),
        ((".hidden", "a.csv"), ".hidden/*.csv", True),
        (("a.csv",), "**/*.csv", True),
        (("x", "y", "a.csv"), "**/*.csv", True),
    ],
)
def test_matches_pattern_never_walks_a_hidden_folder_or_name(
    parts: tuple[str, ...], pattern: str, expected: bool
) -> None:
    from dango.ingestion.file_listing import matches_pattern

    assert matches_pattern(parts, pattern) is expected
