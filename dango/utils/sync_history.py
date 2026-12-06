"""dango/utils/sync_history.py

Shared sync history management for both CLI and Web UI.
"""

import json
import logging
from pathlib import Path
from typing import Any

from dango.utils.possible_duplicates import history_field, read_warning
from dango.utils.redact import redact_error_fields

logger = logging.getLogger(__name__)


def get_sync_history_file(project_root: Path, source_name: str) -> Path:
    """Get path to sync history file for a source"""
    history_dir = project_root / ".dango" / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    return history_dir / f"{source_name}.json"


def save_sync_history_entry(project_root: Path, source_name: str, entry: dict[str, Any]) -> None:
    """Save a sync history entry for a source"""
    history_file = get_sync_history_file(project_root, source_name)

    try:
        # Load existing history
        history = []
        if history_file.exists():
            with open(history_file, encoding="utf-8") as f:
                history = json.load(f)

        # A saved "rows may be loaded twice" warning is noted in every entry until it is cleared
        warning = read_warning(project_root, source_name)
        if warning is not None and "possible_duplicates" not in entry:
            entry = {**entry, "possible_duplicates": history_field(warning)}

        # Add new entry (error text can carry a source credential: redact it once, here)
        history.append(redact_error_fields(project_root, entry, source_name))

        # Keep only last 100 entries
        if len(history) > 100:
            history = history[-100:]

        # Save back
        with open(history_file, "w", encoding="utf-8", newline="\n") as f:
            json.dump(history, f, indent=2)

    except Exception as e:
        logger.warning("Failed to save sync history for %s: %s", source_name, e)


def get_earliest_start_date(project_root: Path, source_name: str) -> str | None:
    """Get the earliest start_date among successful syncs for a source.

    Used for gap fill detection: if a user provides a start_date earlier
    than any previous sync, the gap between the two dates needs filling.

    Returns:
        ISO date string of earliest start_date, or None if no history.
    """
    history_file = get_sync_history_file(project_root, source_name)
    if not history_file.exists():
        return None

    try:
        with open(history_file, encoding="utf-8") as f:
            history: list[dict[str, Any]] = json.load(f)

        earliest: str | None = None
        for entry in history:
            if entry.get("status") != "success":
                continue
            sd = entry.get("start_date")
            if sd and isinstance(sd, str):
                if earliest is None or sd < earliest:
                    earliest = sd
        return earliest
    except Exception:
        return None


def update_last_sync_entry(project_root: Path, source_name: str, updates: dict[str, Any]) -> None:
    """Update the most recent sync history entry with additional fields."""
    history_file = get_sync_history_file(project_root, source_name)
    try:
        if not history_file.exists():
            return
        with open(history_file, encoding="utf-8") as f:
            history = json.load(f)
        if history:
            history[-1].update(redact_error_fields(project_root, updates, source_name))
            with open(history_file, "w", encoding="utf-8", newline="\n") as f:
                json.dump(history, f, indent=2)
    except Exception as e:
        logger.warning("Failed to update sync history for %s: %s", source_name, e)


def load_sync_history(
    project_root: Path, source_name: str, limit: int = 10
) -> list[dict[str, Any]]:
    """Load sync history for a source"""
    history_file = get_sync_history_file(project_root, source_name)

    if not history_file.exists():
        return []

    try:
        with open(history_file, encoding="utf-8") as f:
            history = json.load(f)
            # Return most recent entries first. Entries written before errors were redacted
            # on save can still hold raw text, so redact on read as well.
            recent = history[-limit:][::-1] if history else []
            return [redact_error_fields(project_root, e, source_name) for e in recent]
    except Exception as e:
        logger.warning("Failed to load sync history for %s: %s", source_name, e)
        return []
