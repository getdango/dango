"""dango/utils/yaml_errors.py

The text of a YAML parse error without the quoted source line.

Level 0 module (PyYAML only). When YAML is parsed from a string, PyYAML's message quotes the line
it stopped at, with a caret under it; that line can hold a password typed into a config file. The
text here keeps the problem, the context and the line and column numbers, and leaves out the
quoted lines (the form PyYAML itself uses for a file stream).
"""

from __future__ import annotations

import copy

import yaml


def _without_snippet(mark: object) -> object:
    """A copy of a PyYAML mark that prints no quoted line (no buffer to quote from)."""
    if mark is None or not hasattr(mark, "buffer"):
        return mark
    bare = copy.copy(mark)
    bare.buffer = None  # type: ignore[attr-defined]
    return bare


def yaml_error_text(error: BaseException) -> str:
    """``str(error)`` for a YAML error, minus any quoted source line. Never raises."""
    try:
        if isinstance(error, yaml.MarkedYAMLError):
            bare = copy.copy(error)
            bare.context_mark = _without_snippet(error.context_mark)  # type: ignore[assignment]
            bare.problem_mark = _without_snippet(error.problem_mark)  # type: ignore[assignment]
            return str(bare)
        return str(error)
    except Exception:  # noqa: BLE001 - an error message must never fail to build
        return "invalid YAML"
