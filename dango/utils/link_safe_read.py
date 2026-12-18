"""dango/utils/link_safe_read.py

Read a small file without following links, on systems without ``O_NOFOLLOW`` and ``dir_fd`` (Windows).
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

#: Reparse tags with this bit stand for another path (symbolic links, junctions).  Other reparse
#: points, such as cloud-sync placeholders, are the file itself.
_NAME_SURROGATE_TAG = 0x20000000


def is_link(info: os.stat_result) -> bool:
    """True if the ``os.lstat`` result describes a symbolic link, junction or similar redirect."""
    if stat.S_ISLNK(info.st_mode):
        return True
    if not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    tag = getattr(info, "st_reparse_tag", 0)
    return not tag or bool(tag & _NAME_SURROGATE_TAG)


def read_text_refusing_links(path: Path, max_bytes: int) -> str:
    """UTF-8 text of *path*: a plain file with one name, in a directory that is not a link.

    Neither *path* nor its parent directory may be a link or junction, and the file opened
    must be the one that was checked, so the text never comes from somewhere else through
    either of them.  Directories further up may be links.

    Raises:
        OSError: One of those conditions does not hold, the file is larger than *max_bytes*,
            or it cannot be read.
        UnicodeDecodeError: It is not UTF-8.
    """
    parent = os.lstat(path.parent)
    if is_link(parent) or not stat.S_ISDIR(parent.st_mode):
        raise OSError(f"{path.parent} is a link or not a directory")
    checked = os.lstat(path)
    if is_link(checked):
        raise OSError(f"{path} is a link")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(fd)
        if not os.path.samestat(checked, info):
            raise OSError(f"{path} changed while it was being opened")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > max_bytes:
            raise OSError("not a regular file of reasonable size")
        with os.fdopen(fd, encoding="utf-8", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)
