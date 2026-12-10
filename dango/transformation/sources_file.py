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
    "edited": (
        "Dango did not change it: it was edited, or it holds a version Dango has no record of "
        "(written by an earlier Dango version, or restored from an older backup)."
    ),
    "write_failed": "Dango could not update it (is it read-only or open in another program?).",
}


@dataclass
class Listing:
    """What became of the tables that no schema file listed."""

    added: list[str] = field(default_factory=list)
    unlisted: list[str] = field(default_factory=list)
    reason: str = ""


def load_yaml(text: str | bytes) -> Any:
    """Parse YAML safely, with libyaml when PyYAML was built with it (much faster)."""
    if hasattr(yaml, "CSafeLoader"):
        return yaml.load(text, Loader=yaml.CSafeLoader)
    return yaml.safe_load(text)


class SchemaFiles:
    """What the dbt project's schema files declare; each file is parsed once per instance."""

    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        # path -> (parsed without error, {source name: table names})
        self._files: dict[Path, tuple[bool, dict[str, set[str]]]] = {}
        self._declared: dict[str, set[str]] | None = None
        self._written: dict[str, set[str]] = {}

    def readable(self, path: Path) -> bool:
        """False when *path* cannot be read as YAML."""
        return self._read(path)[0]

    def tables(self, source_name: str) -> set[str]:
        """Table names declared for *source_name*, by a schema file or by this run."""
        if self._declared is None:
            self._declared = {}
            for path in self._paths():
                for name, tables in self._read(path)[1].items():
                    self._declared.setdefault(name, set()).update(tables)
        return self._declared.get(source_name, set()) | self._written.get(source_name, set())

    def add(self, source_name: str, tables: list[str]) -> None:
        """Note tables this run has just written into a sources file."""
        self._written.setdefault(source_name, set()).update(tables)

    def _paths(self) -> list[Path]:
        dbt_dir = self.project_root / "dbt"
        try:
            config = load_yaml((dbt_dir / "dbt_project.yml").read_text(encoding="utf-8"))
        except (OSError, ValueError, yaml.YAMLError):
            config = None
        paths: dict[Path, None] = {}  # ordered, and one entry when folders overlap
        for key, default in _RESOURCE_PATHS.items():
            configured = config.get(key) if isinstance(config, dict) else None
            for folder in configured if isinstance(configured, list) else [default]:
                for path in (dbt_dir / str(folder)).rglob("*"):
                    if path.suffix in (".yml", ".yaml"):
                        paths[path] = None
        return list(paths)

    def _read(self, path: Path) -> tuple[bool, dict[str, set[str]]]:
        if path not in self._files:
            try:
                data = load_yaml(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, yaml.YAMLError):
                self._files[path] = (False, {})
            else:
                self._files[path] = (True, _sources_in(data))
        return self._files[path]


def _sources_in(data: Any) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    sources = data.get("sources") if isinstance(data, dict) else None
    for source in sources if isinstance(sources, list) else []:
        try:
            names = {str(table["name"]) for table in source.get("tables") or []}
            found.setdefault(source["name"], set()).update(names)
        except (KeyError, TypeError, AttributeError):
            continue  # an entry dbt cannot read either
    return found


def list_new_tables(
    schema_files: SchemaFiles,
    source_name: str,
    sources_file: Path,
    tables: list[str],
    render: Callable[[list[str]], str] | None,
) -> Listing:
    """Append to an existing *sources_file* the *tables* that nothing declares yet.

    Args:
        schema_files: The run's view of the project's schema files.
        source_name: Source whose declarations are checked.
        sources_file: ``sources_<name>.yml``; nothing happens when it does not exist.
        tables: Tables that staging models read.
        render: Returns a complete sources file for the given tables; ``None`` when the
            caller must not change the file.
    """
    if not tables or not sources_file.exists():
        return Listing()
    declared = schema_files.tables(source_name)
    missing = [name for name in dict.fromkeys(tables) if name not in declared]
    if not missing:
        return Listing()

    if not schema_files.readable(sources_file):
        return Listing(unlisted=missing, reason="unreadable")
    if render is None:
        return Listing(unlisted=missing, reason="models_only")
    project_root = schema_files.project_root
    # A checkout that converted the line endings (git on Windows) is not an edit.
    if not is_unmodified(project_root, sources_file, ignore_line_endings=True):
        return Listing(unlisted=missing, reason="edited")
    if not _append(project_root, sources_file, render(missing)):
        return Listing(unlisted=missing, reason="write_failed")
    schema_files.add(source_name, missing)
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
        expected = load_yaml(original)
        expected["sources"][0]["tables"].extend(load_yaml("tables:\n" + block)["tables"])
        if load_yaml(updated) != expected:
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
    """Print what was added to a sources file or has to be added; or why a source's models failed."""
    from dango.utils.activity_log import log_activity

    def out(text: str, style: str | None = None) -> None:
        """Print one line as it is: no markup, highlighting or wrapping."""
        console.print(text, style=style, markup=False, highlight=False, soft_wrap=True)

    for notice in notices:
        if "error" in notice:
            # Generation failed for this source: no staging model was written for it.
            from dango.utils.error_text import redacted_error_text

            source = notice["source"]
            reason = redacted_error_text(project_root, notice["error"])
            out(f"Could not generate staging models for {source}: {reason}", "red")
            out(f"  Fix the cause, then run: dango generate   (or: dango sync {source})")
            log_activity(
                project_root, "error", source, f"Could not generate staging models: {reason}"
            )
            continue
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
        if notice["reason"] == "edited":
            out(
                "  If you never edited that file, you can instead move it out of the dbt folder "
                "(keep the copy) and run 'dango generate': Dango writes it again with the tables "
                "now in the warehouse and keeps it up to date. Edits in the old copy are not "
                "carried over. A table it lists that is no longer in the warehouse is left out: if "
                "that table still has a staging model (stg_<source>__<table>.sql), delete that "
                "model too, or dbt stops."
            )
        if notice["missing"]:
            out(f"  No staging model is written until then for: {', '.join(notice['missing'])}")
        if notice["broken"]:
            out(f"  dbt fails until then: staging models exist for {', '.join(notice['broken'])}")
        log_activity(project_root, "warning", source, f"{path} does not list: {names}. {fix}")
