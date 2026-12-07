"""dango/config/source_paths.py

Spelling of project-relative paths stored in config files: forward slashes, with older spellings still read.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePath, PureWindowsPath


def portable_directory(value: PurePath) -> str:
    """The text to store for *value*: ``/`` separators for a relative path.

    A path with a drive or a leading separator is not portable between computers and is stored
    exactly as it is.
    """
    return str(value) if value.anchor else value.as_posix()


def read_directory(project_root: Path, directory: str) -> str:
    """The directory a stored value means on this computer.

    Windows used to write relative directories with backslashes, which on macOS and Linux are
    part of a name rather than separators. Only such a value is changed: relative, with
    backslashes and no ``/``, and not naming something that exists as written (a folder whose
    name holds backslashes keeps being used). Absolute and drive paths are never changed.
    """
    if "\\" not in directory or "/" in directory or PureWindowsPath(directory).anchor:
        return directory
    if os.path.exists(os.path.join(project_root, directory)):
        return directory
    return directory.replace("\\", "/")


def local_separators_to_posix(value: str) -> str:
    """*value* with this computer's separator written as ``/``.

    For script names, which are matched as text: on Windows ``a\\b.py`` and ``a/b.py`` are the
    same file. Elsewhere a backslash is part of a name and is kept.
    """
    return value.replace(os.sep, "/")
