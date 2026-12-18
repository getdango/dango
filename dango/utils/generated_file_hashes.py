"""dango/utils/generated_file_hashes.py

SHA-256 record of the bytes Dango last wrote to a generated file the user may edit. A later
automatic rewrite is allowed only while the file still matches its record, so a file the user
changed (or a project with no record) is never rewritten.

The record also keeps the hashes of earlier versions Dango wrote (``earlier``, at most
``EARLIER_KEPT`` per file). A backup restore can put an earlier version back while the record
stays (``.dango/state`` is not in backups); those bytes are still Dango's, so they count too.
Older Dango versions read only ``files`` and ignore ``earlier``.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from dango.logging import get_logger
from dango.utils.file_lock import exclusive_file_lock

logger = get_logger(__name__)

SIDECAR_NAME = "staging_yaml_hashes.json"
EARLIER_KEPT = 50  # earlier versions remembered per file


def _sidecar(project_root: Path) -> Path:
    return project_root / ".dango" / "state" / SIDECAR_NAME


def _key(project_root: Path, path: Path) -> str:
    return path.resolve().relative_to(project_root.resolve()).as_posix()


def _read_sidecar(project_root: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """The current hash of each file and its earlier ones; empty when missing or unreadable."""
    try:
        data = json.loads(_sidecar(project_root).read_text(encoding="utf-8"))
        version = data.get("version") if isinstance(data, dict) else None
        # Exactly the integer 1 (not True, 1.0 or "1"): any other record format is untrusted.
        if type(version) is not int or version != 1:
            return {}, {}
        files = {str(k): str(v) for k, v in data["files"].items()}
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return {}, {}
    earlier: dict[str, list[str]] = {}
    raw = data.get("earlier")
    if isinstance(raw, dict):
        for key, hashes in raw.items():
            if isinstance(hashes, list):
                earlier[str(key)] = [str(h) for h in hashes if isinstance(h, str)]
    return files, earlier


def _read_records(project_root: Path) -> dict[str, str]:
    """The recorded current hashes; empty when the record is missing or unreadable."""
    return _read_sidecar(project_root)[0]


def _digest(path: Path, ignore_line_endings: bool = False) -> str:
    data = path.read_bytes()
    if ignore_line_endings:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def is_unmodified(project_root: Path, path: Path, *, ignore_line_endings: bool = False) -> bool:
    """True when ``path`` exists and its bytes are a version Dango recorded for it.

    That is the version Dango wrote last, or one of the earlier ones it remembers (a backup restore
    can put one of those back). With ``ignore_line_endings`` CRLF counts as LF; the file must have
    been recorded the same way.
    """
    try:
        files, earlier = _read_sidecar(project_root)
        key = _key(project_root, path)
        if key not in files:
            return False
        digest = _digest(path, ignore_line_endings)
        return digest == files[key] or digest in earlier.get(key, [])
    except (OSError, ValueError):
        return False


def record_current(project_root: Path, path: Path, *, ignore_line_endings: bool = False) -> bool:
    """Record the hash of the file as it is on disk now. Never raises; False if not recorded.

    Under a file lock: two syncs recording at the same moment each keep the other's entries.
    """
    tmp_name = None
    try:
        target = _sidecar(project_root)
        with exclusive_file_lock(target.with_suffix(".lock")):
            records = _read_records(project_root)
            earlier = _read_sidecar(project_root)[1]
            key, digest = _key(project_root, path), _digest(path, ignore_line_endings)
            previous = records.get(key)
            if previous is not None and previous != digest:
                kept = [h for h in earlier.get(key, []) if h not in (previous, digest)]
                earlier[key] = [*kept, previous][-EARLIER_KEPT:]
            records[key] = digest
            target.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, object] = {"version": 1, "files": records}
            if any(earlier.values()):  # no earlier version: the file stays as older Dango writes it
                data["earlier"] = {k: v for k, v in earlier.items() if v}
            payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", newline="\n", dir=target.parent, suffix=".tmp", delete=False
            ) as tmp:
                tmp_name = tmp.name
                tmp.write(payload)
            os.replace(tmp_name, target)
        return True
    except (OSError, ValueError):
        logger.warning("generated_file_hash_not_recorded", file=str(path), exc_info=True)
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        return False
