"""dango/transformation/sources_file.py

Lists tables that appear after ``sources_<name>.yml`` was first written. Only a file that is still
what Dango wrote is changed, and only by appending entries; otherwise the user is told what to add.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console

from dango.logging import get_logger
from dango.utils.dbt_escaping import yaml_scalar
from dango.utils.generated_file_hashes import is_unmodified, record_current

logger = get_logger(__name__)

# dbt reads `sources:` from the schema files under any of these project paths.
_RESOURCE_PATHS = {
    "model-paths": "models",
    "seed-paths": "seeds",
    "snapshot-paths": "snapshots",
    "analysis-paths": "analyses",
    "macro-paths": "macros",
}

_WHY = {
    "edited": "Dango did not change it: it was edited, or an earlier Dango version wrote it.",
    "write_failed": "Dango could not update it (is it read-only or open in another program?).",
}


@dataclass
class Listing:
    """What became of the tables that no schema file listed."""

    added: list[str] = field(default_factory=list)
    unlisted: list[str] = field(default_factory=list)
    reason: str = ""


def declared_tables(project_root: Path, source_name: str) -> set[str]:
    """Table names that any schema file of the dbt project declares for *source_name*."""
    dbt_dir = project_root / "dbt"
    try:
        config = yaml.safe_load((dbt_dir / "dbt_project.yml").read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        config = None

    names: set[str] = set()
    for key, default in _RESOURCE_PATHS.items():
        configured = config.get(key) if isinstance(config, dict) else None
        for folder in configured if isinstance(configured, list) else [default]:
            for path in (dbt_dir / str(folder)).rglob("*"):
                if path.suffix in (".yml", ".yaml"):
                    names |= _tables_in(path, source_name)
    return names


def _tables_in(path: Path, source_name: str) -> set[str]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return {
            str(table["name"])
            for source in data["sources"]
            if source["name"] == source_name
            for table in source.get("tables") or []
        }
    except (OSError, ValueError, yaml.YAMLError, KeyError, TypeError, AttributeError):
        return set()  # not a schema file with sources (or one dbt cannot read either)


def list_new_tables(
    project_root: Path,
    source_name: str,
    sources_file: Path,
    tables: list[str],
    render: Callable[[list[str]], str] | None,
) -> Listing:
    """Append to an existing *sources_file* the *tables* that nothing declares yet.

    Args:
        project_root: Path to the Dango project root.
        source_name: Source whose declarations are checked.
        sources_file: ``sources_<name>.yml``; nothing happens when it does not exist.
        tables: Tables that staging models read.
        render: Returns a complete sources file for the given tables; ``None`` when the
            caller must not change the file.
    """
    if not tables or not sources_file.exists():
        return Listing()
    declared = declared_tables(project_root, source_name)
    missing = [name for name in dict.fromkeys(tables) if name not in declared]
    if not missing:
        return Listing()

    try:
        yaml.safe_load(sources_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return Listing(unlisted=missing, reason="unreadable")
    if render is None:
        return Listing(unlisted=missing, reason="models_only")
    # A checkout that converted the line endings (git on Windows) is not an edit.
    if not is_unmodified(project_root, sources_file, ignore_line_endings=True):
        return Listing(unlisted=missing, reason="edited")
    if not _append(project_root, sources_file, render(missing)):
        return Listing(unlisted=missing, reason="write_failed")
    return Listing(added=missing)


def _append(project_root: Path, sources_file: Path, rendered: str) -> bool:
    """Add the table entries of *rendered* after the existing bytes, which stay as they are."""
    tmp_name = None
    try:
        target = sources_file.resolve()
        if not os.access(target, os.W_OK):
            return False  # replacing it would get round a read-only flag
        original = target.read_bytes()
        block = rendered.split("\n    tables:\n", 1)[1]
        newline = b"\r\n" if b"\r\n" in original else b"\n"
        updated = original + block.encode("utf-8").replace(b"\n", newline)

        # The result must be the old document plus the new tables, nothing else.
        expected = yaml.safe_load(original)
        expected["sources"][0]["tables"].extend(yaml.safe_load("tables:\n" + block)["tables"])
        if yaml.safe_load(updated) != expected:
            return False

        with tempfile.NamedTemporaryFile(
            "wb", dir=target.parent, suffix=".tmp", delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(updated)
        shutil.copymode(target, tmp_name)
        if target.read_bytes() != original:
            raise OSError("the file changed while it was being updated")
        os.replace(tmp_name, target)
    except (OSError, ValueError, yaml.YAMLError, KeyError, IndexError, TypeError, AttributeError):
        logger.warning("sources_file_not_updated", file=str(sources_file), exc_info=True)
        if tmp_name:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
        return False
    record_current(project_root, sources_file, ignore_line_endings=True)
    return True


def apply_registry_descriptions(
    source_name: str, source_type: str, tables: list[dict[str, Any]]
) -> None:
    """Replace placeholder column descriptions with the source registry's. Mutates *tables*."""
    import warnings

    from dango.ingestion.sources.registry import get_source_metadata  # lazy import

    # Keyed by the source type (registry key), not the source name.
    col_descs = (get_source_metadata(source_type) or {}).get("column_descriptions", {})
    for table in tables:
        table_descs = col_descs.get(table["name"], {})
        unknown = set(table_descs) - {col["name"] for col in table["columns"]}
        if unknown:
            warnings.warn(
                f"Source '{source_name}' registry describes columns that don't exist in table "
                f"'{table['name']}': {unknown}. These descriptions will be ignored.",
                stacklevel=3,
            )
        for col in table["columns"]:
            if col["name"] in table_descs:
                col["description"] = table_descs[col["name"]]


def report_source_notices(
    console: Console, project_root: Path, notices: list[dict[str, Any]]
) -> None:
    """Print what was added to a sources file, or what the user has to add to it."""
    from dango.utils.activity_log import log_activity

    def out(text: str, style: str | None = None) -> None:
        """Print one line as it is: no markup, highlighting or wrapping."""
        console.print(text, style=style, markup=False, highlight=False, soft_wrap=True)

    for notice in notices:
        source, path = notice["source"], notice["file"]
        if notice["added"]:
            out(f"Added to {path}: {', '.join(notice['added'])}", "dim")
        unlisted = notice["missing"] + notice["broken"]
        if not unlisted:
            continue
        names = ", ".join(unlisted)
        out(f"Action needed: {path} does not list these tables: {names}", "yellow")
        if notice["reason"] == "models_only":
            fix = "Run 'dango generate' without --models."
            out(f"  'dango generate --models' leaves that file unchanged. {fix}")
        elif notice["reason"] == "unreadable":
            fix = "Fix the YAML in that file, then sync again."
            out(f"  It is not valid YAML, so Dango did not change it. {fix}")
        else:
            fix = "Add them under 'tables:' in that file, then sync again."
            out(f"  {_WHY[notice['reason']]}")
            out('  Add under "tables:" in that file:')
            for table in unlisted:
                out(f"      - name: {yaml_scalar(table)}")
            out(f"  Then run: dango sync {source}   (or: dango generate)")
        if notice["missing"]:
            out(f"  No staging model is written until then for: {', '.join(notice['missing'])}")
        if notice["broken"]:
            out(f"  dbt fails until then: staging models exist for {', '.join(notice['broken'])}")
        log_activity(project_root, "warning", source, f"{path} does not list: {names}. {fix}")
