"""tests/windows_exclusions.py

Reads ``windows_exclusions.yml``, the list of tests that do not run on Windows.

``tests/conftest.py`` applies the list on Windows only; ``tests/unit/test_windows_exclusions.py``
fails when an entry no longer names a test.
"""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

LIST_FILE = Path(__file__).with_name("windows_exclusions.yml")


class _UniqueKeyLoader(yaml.SafeLoader):
    """Refuses a repeated key: plain YAML keeps the last one and silently drops the earlier group."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        repeated = sorted({str(key) for key in keys if keys.count(key) > 1})
        if repeated:
            raise ValueError(f"duplicate key in the exclusion list: {repeated}")
        return super().construct_mapping(node, deep=deep)


def load(text: str) -> dict[str, Any]:
    """Parse the exclusion list's YAML."""
    data: dict[str, Any] = yaml.load(text, Loader=_UniqueKeyLoader)  # a SafeLoader subclass
    return data


@lru_cache(maxsize=1)
def _data() -> dict[str, Any]:
    return load(LIST_FILE.read_text(encoding="utf-8"))


def whole_files() -> dict[str, str]:
    """Files that cannot be imported on Windows and hold no portable test: path -> reason."""
    return dict(_data()["whole_files"])


def tests_by_reason() -> dict[str, dict[str, list[str]]]:
    """reason -> test file -> test names."""
    return dict(_data()["tests"])


def excluded_ids() -> set[str]:
    """Every excluded test as ``path::name``."""
    return {
        f"{path}::{name}"
        for files in tests_by_reason().values()
        for path, names in files.items()
        for name in names
    }


def is_excluded(nodeid: str, ids: set[str]) -> bool:
    """Whether *nodeid* is in *ids*, by its full id or by its name without the parameters."""
    return nodeid in ids or nodeid.split("[", 1)[0] in ids


def active() -> bool:
    """The list applies on Windows; ``DANGO_ALL_TESTS=1`` turns it off."""
    return sys.platform == "win32" and os.environ.get("DANGO_ALL_TESTS") != "1"
