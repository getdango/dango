"""dango/web/routes/scripts_helpers.py

Discovery, validation, history, and audit helpers for script management.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from dango.auth.audit import AuditEvent, log_auth_event
from dango.auth.models import User
from dango.config.scripts import load_scripts_config
from dango.logging import get_logger
from dango.platform.script_launch import ScriptHandle
from dango.utils.redact import load_secret_values, redact_nested

logger = get_logger(__name__)

# Module-level state: tracks running subprocesses for cancel support.
# Keyed by relative script path (e.g., "marketing/report.py").
_running_processes: dict[str, ScriptHandle] = {}

# Tracks scripts with a cancellation in flight to prevent duplicate audit
# events from rapid double-clicks on the Cancel button.
_cancelling: set[str] = set()

_MAX_STDOUT_SIZE = 1_048_576  # 1 MB
_MAX_STDERR_SIZE = 1_048_576  # 1 MB


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _audit(
    event: AuditEvent,
    user: User,
    request: Request,
    project_root: Path,
    **extra: Any,
) -> None:
    """Log an audit event with standard fields."""
    log_auth_event(
        event,
        user_id=user.id,
        email=user.email,
        ip=request.client.host if request.client else None,
        details=extra,
        log_dir=project_root / ".dango" / "logs",
    )


def _get_scripts_dir(project_root: Path) -> Path:
    """Return the ``scripts/`` directory, creating it if missing."""
    scripts_dir = project_root / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    return scripts_dir


def _get_history_dir(project_root: Path) -> Path:
    """Return the script history directory, creating it if missing."""
    history_dir = project_root / ".dango" / "logs" / "scripts"
    history_dir.mkdir(parents=True, exist_ok=True)
    return history_dir


def _get_log_dir(project_root: Path) -> Path:
    """Return the script run log directory, creating it if missing."""
    log_dir = _get_history_dir(project_root) / "runs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def _get_history_file(project_root: Path, script_name: str) -> Path:
    """Return the JSONL history file path for a script."""
    safe = _safe_filename(script_name)
    return _get_history_dir(project_root) / f"{safe}.jsonl"


def _safe_filename(script_name: str) -> str:
    """Replace ``/`` with ``__`` for filesystem-safe filenames."""
    return script_name.replace("/", "__").replace("\\", "__")


def _is_hidden_script(rel: Path) -> bool:
    """True for paths discovery never lists: ``__init__.py``, dotfiles, ``_``-prefixed names/dirs."""
    if rel.name == "__init__.py" or rel.name.startswith("."):
        return True
    return any(part.startswith("_") for part in rel.parts)


def _discover_scripts(project_root: Path) -> list[dict[str, Any]]:
    """Recursively walk ``scripts/`` and return sorted ``.py`` file entries.

    Skips ``__init__.py``, dotfiles, and ``_``-prefixed files and dirs. Each
    entry includes ``timeout_seconds`` — the effective run timeout, from
    ``.dango/scripts.yml`` if configured, otherwise the default (see
    ``dango.config.scripts``, 1.0.8-BUGS-FOUND).
    """
    scripts_dir = _get_scripts_dir(project_root)
    result: list[dict[str, Any]] = []

    if not scripts_dir.exists():
        return result

    scripts_config = load_scripts_config(project_root)

    for py_file in sorted(scripts_dir.rglob("*.py")):
        rel = py_file.relative_to(scripts_dir)
        if _is_hidden_script(rel):
            continue

        rel_path = rel.as_posix()  # the key in scripts.yml and schedules.yml
        result.append(
            {
                "name": rel_path,
                "path": rel_path,
                "timeout_seconds": scripts_config.timeout_for(rel_path),
            }
        )

    return result


def _get_script_timeout(project_root: Path, script_name: str) -> int:
    """Effective run timeout for one script (see ``_discover_scripts()``)."""
    return load_scripts_config(project_root).timeout_for(script_name)


def _validate_script_path(project_root: Path, script_name: str) -> Path | JSONResponse:
    """Resolve and validate a script path.

    Returns the absolute ``Path`` on success, or a ``JSONResponse`` on
    failure (404 if not found, 400 if path traversal detected).
    """
    scripts_dir = _get_scripts_dir(project_root).resolve()
    script_path = (scripts_dir / script_name).resolve()

    # Prevent path traversal: the resolved path must lie inside scripts/ (a component-wise
    # test, so a sibling such as scripts_old/ does not pass), be a .py file, and not be one
    # of the paths discovery hides.
    if not script_path.is_relative_to(scripts_dir):
        return JSONResponse(
            status_code=400,
            content={
                "error_code": "DANGO-SC001",
                "message": "Invalid script path.",
            },
        )
    if script_path.suffix != ".py" or _is_hidden_script(script_path.relative_to(scripts_dir)):
        return JSONResponse(
            status_code=404,
            content={
                "error_code": "DANGO-SC002",
                "message": f"Script {script_name!r} not found.",
            },
        )

    if not script_path.exists() or not script_path.is_file():
        return JSONResponse(
            status_code=404,
            content={
                "error_code": "DANGO-SC002",
                "message": f"Script {script_name!r} not found.",
            },
        )

    return script_path


def _load_history(
    project_root: Path,
    script_name: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Read execution history from JSONL, newest first."""
    history_file = _get_history_file(project_root, script_name)
    if not history_file.exists():
        return []

    entries: list[dict[str, Any]] = []
    try:
        with open(history_file, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    logger.warning("script_history_corrupt_line", path=str(history_file))
                    continue
    except OSError:
        logger.warning("script_history_read_failed", path=str(history_file), exc_info=True)
        return []

    # Newest first
    entries.reverse()
    if limit > 0:
        entries = entries[:limit]
    # Entries written by older versions can hold unredacted error text; every role can read them
    secrets = load_secret_values(project_root)
    redacted: list[dict[str, Any]] = redact_nested(entries, secrets)
    return redacted


def _append_history(project_root: Path, script_name: str, entry: dict[str, Any]) -> None:
    """Append one JSON line to the script's history file."""
    history_file = _get_history_file(project_root, script_name)
    try:
        with open(history_file, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        logger.warning("script_history_write_failed", path=str(history_file), exc_info=True)
