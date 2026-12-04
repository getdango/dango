"""tests/factories/late_table_projects.py

Scratch projects for the late-table tests: a real DuckDB warehouse and the real model generator.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import yaml

from dango.config.models import DataSource, SourceType
from dango.transformation.generator import DbtModelGenerator

STAGING = Path("dbt") / "models" / "staging"


def add_tables(root: Path, *names: str, source: str = "shop") -> None:
    """Create the named raw tables for *source* in the project's warehouse."""
    db = root / "data" / "warehouse.duckdb"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(db))
    try:
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS raw_{source}")
        for name in names:
            conn.execute(f'CREATE TABLE raw_{source}."{name}" (id INTEGER, note VARCHAR)')
    finally:
        conn.close()


def stripe_source(name: str = "shop", kind: SourceType = SourceType.STRIPE) -> DataSource:
    """A source with no configured endpoints, so its tables are discovered."""
    return DataSource(name=name, type=kind)


def generate(root: Path, *sources: DataSource, **kwargs: Any) -> dict[str, Any]:
    """Run the generator as a sync does and return its summary."""
    kwargs.setdefault("skip_customized", True)
    summary = DbtModelGenerator(root).generate_all_models(
        list(sources or [stripe_source()]), **kwargs
    )
    assert summary["errors"] == []
    return summary


def sources_file_path(root: Path, source: str = "shop") -> Path:
    """``sources_<source>.yml`` of the project."""
    return root / STAGING / f"sources_{source}.yml"


def model_path(root: Path, table: str, source: str = "shop") -> Path:
    """The staging model of *table*."""
    return root / STAGING / f"stg_{source}__{table}.sql"


def declared(root: Path, source: str = "shop") -> list[str]:
    """Table names listed in the sources file."""
    data = yaml.safe_load(sources_file_path(root, source).read_text(encoding="utf-8"))
    return [t["name"] for t in data["sources"][0]["tables"]]


def notice_for(summary: dict[str, Any], source: str = "shop") -> dict[str, Any]:
    """The one source notice for *source*."""
    found = [n for n in summary.get("source_notices", []) if n["source"] == source]
    assert len(found) == 1, summary.get("source_notices")
    return found[0]


def first_sync(root: Path) -> bytes:
    """A first sync with only ``orders``; returns the sources file's bytes."""
    add_tables(root, "orders")
    generate(root)
    return sources_file_path(root).read_bytes()


def write(path: Path, text: str) -> None:
    """Write *text* as UTF-8 with LF endings."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def assert_withheld(root: Path, summary: dict[str, Any], before: bytes, reason: str) -> None:
    """The file is untouched, no model for ``refunds``, and a notice says why."""
    assert sources_file_path(root).read_bytes() == before
    assert not model_path(root, "refunds").exists()
    assert model_path(root, "orders").exists()
    notice = notice_for(summary)
    assert notice["file"] == "dbt/models/staging/sources_shop.yml"
    assert notice["missing"] == ["refunds"]
    assert notice["reason"] == reason
