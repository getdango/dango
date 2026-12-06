"""tests/unit/test_watcher_moved_files.py

The file watcher notices a file saved by renaming a temporary copy over it, as Dango's atomic writer does.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from watchdog.events import FileModifiedEvent, FileMovedEvent

from dango.platform.local.watcher import DebouncedFileHandler

pytestmark = pytest.mark.unit


@pytest.fixture
def handler() -> Iterator[DebouncedFileHandler]:
    made = DebouncedFileHandler(lambda files: None, debounce_seconds=3600, watch_patterns=None)
    yield made
    made.cancel_timer()


def _with_patterns(handler: DebouncedFileHandler, patterns: set[str]) -> DebouncedFileHandler:
    handler.watch_patterns = patterns
    return handler


def test_rename_of_a_temporary_copy_over_a_watched_file_counts(
    handler: DebouncedFileHandler, tmp_path: Path
) -> None:
    _with_patterns(handler, {"sources.yml"})
    target = tmp_path / "sources.yml"

    handler.on_moved(FileMovedEvent(str(tmp_path / "sources.yml.0123abcd.tmp"), str(target)))

    assert handler._pending_files == {str(target)}


def test_temporary_copy_alone_does_not_count(handler: DebouncedFileHandler, tmp_path: Path) -> None:
    _with_patterns(handler, {"*.yml", "*.sql"})

    handler.on_modified(FileModifiedEvent(str(tmp_path / "schema.yml.0123abcd.tmp")))

    assert handler._pending_files == set()


def test_moving_a_watched_file_away_still_counts(
    handler: DebouncedFileHandler, tmp_path: Path
) -> None:
    _with_patterns(handler, {"*.csv"})
    source = tmp_path / "orders.csv"

    handler.on_moved(FileMovedEvent(str(source), str(tmp_path / "archive" / "orders.bak")))

    assert handler._pending_files == {str(source)}
