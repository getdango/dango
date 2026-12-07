"""dango/ingestion/sources/setup_default_config.py

Write a source type's registry default configuration to ``.dlt/config.toml``.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from dango.config.transaction import config_transaction, write_config_text
from dango.ingestion.sources.registry import get_source_metadata
from dango.logging import get_logger

logger = get_logger(__name__)

_GA4_QUERY_NOTES = (
    "",
    "Default queries for Google Analytics 4",
    "Each query creates a table with the specified dimensions and metrics",
    "Customize by editing, adding, or removing queries",
    "GA4 API limits: max 9 dimensions, 10 metrics per query",
    "Docs: https://developers.google.com/analytics/devguides/reporting/data/v1",
    "",
)


def _existing_keys(
    config_path: Path, source_type: str, default_config: dict[str, Any]
) -> list[str]:
    """The default keys already set in config.toml (read to ask about them, not to write)."""
    import tomlkit

    try:
        doc = tomlkit.parse(config_path.read_text(encoding="utf-8"))
        table: Any = doc.get("sources", {}).get(source_type, {})
        return [key for key in default_config if key in table]
    except Exception:
        return []


def write_default_config(
    project_root: Path,
    source_type: str,
    *,
    confirm_overwrite: Callable[[str], bool] | None = None,
) -> bool:
    """Write the registry default_config to .dlt/config.toml. True if the file was written.

    A key that is already set is kept unless *confirm_overwrite* says yes. The questions are asked
    before the file is read for the change, never while the configuration lock is held; a key that
    appears after that is kept.
    """
    try:
        import tomlkit

        default_config = (get_source_metadata(source_type) or {}).get("default_config", {})
        if not default_config:
            return False
        config_path = project_root / ".dlt" / "config.toml"
        overwrite: set[str] = set()
        if confirm_overwrite is not None:
            overwrite = {
                k
                for k in _existing_keys(config_path, source_type, default_config)
                if confirm_overwrite(k)
            }
        with config_transaction(project_root):
            config_path.parent.mkdir(parents=True, exist_ok=True)
            doc: Any
            if config_path.exists():
                doc = tomlkit.parse(config_path.read_text(encoding="utf-8"))
            else:
                doc = tomlkit.document()
            if "sources" not in doc:
                doc.add("sources", tomlkit.table())
            if source_type not in doc["sources"]:
                doc["sources"].add(source_type, tomlkit.table())
            source_table = doc["sources"][source_type]

            for key, value in default_config.items():
                if key in source_table:
                    if key in overwrite:
                        source_table[key] = value  # in-place update preserves key position
                    continue  # keep existing value
                if key == "queries":
                    for note in _GA4_QUERY_NOTES:
                        source_table.add(tomlkit.comment(note))
                source_table.add(key, value)

            write_config_text(project_root, config_path, tomlkit.dumps(doc))
        return True
    except Exception as exc:
        logger.warning("default_config_write_failed", source_type=source_type, error=str(exc))
        return False
