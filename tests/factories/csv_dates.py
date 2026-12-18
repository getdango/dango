"""tests/factories/csv_dates.py

A file source over a real DuckDB warehouse, for the CSV date format tests.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
from rich.console import Console

from dango.config.models import CSVSourceConfig, LocalFilesSourceConfig
from dango.ingestion.csv_loader import CSVLoader

NAME = "sales"
SCHEMA = f"raw_{NAME}"


class DateSource:
    """Files in a folder, loaded with ``CSVLoader.load`` into a real warehouse."""

    def __init__(self, root: Path, kind: str = "local_files", **settings: str) -> None:
        self.root = root
        self.data = root / "files"
        self.data.mkdir(parents=True)
        self.db = root / "w.duckdb"
        self.loader = CSVLoader(root, self.db)
        config_class = LocalFilesSourceConfig if kind == "local_files" else CSVSourceConfig
        self.config = config_class(directory=self.data, file_pattern="*.csv", **settings)
        self.output = ""

    def write(self, name: str, *rows: str, header: str = "id,d") -> Path:
        path = self.data / name
        path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
        return path

    def load(self, **kwargs: Any) -> dict[str, Any]:
        console = Console(width=4000, record=True)
        with patch("dango.ingestion.csv_loader.console", console):
            result = self.loader.load(NAME, self.config, SCHEMA, **kwargs)
        self.output = console.export_text()
        return result

    def query(self, sql: str) -> list[tuple]:
        conn = duckdb.connect(str(self.db))
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def values(self, column: str = "d") -> dict[int, Any]:
        ident = '"' + column.replace('"', '""') + '"'
        return dict(self.query(f"SELECT id, {ident} FROM {SCHEMA}.{NAME} ORDER BY id"))

    def type_of(self, column: str = "d") -> str:
        rows = self.query(f"DESCRIBE {SCHEMA}.{NAME}")
        return next(r[1] for r in rows if r[0] == column)
