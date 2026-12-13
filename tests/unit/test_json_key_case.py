"""tests/unit/test_json_key_case.py

JSON keys that differ only in letter case lose no value (register item N3): DuckDB column names
ignore case, so the second key becomes `<key>_1` and keeps its own values; a nested pair is refused
by name. Guards against a DuckDB change that would merge the two silently.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.file_keys import ROW_KEY

pytestmark = pytest.mark.unit


def _load(tmp_path: Path, text: str) -> tuple[dict, Path]:
    files = tmp_path / "files"
    files.mkdir()
    (files / "a.jsonl").write_text(text, encoding="utf-8")
    db = tmp_path / "data" / "warehouse.duckdb"
    db.parent.mkdir()
    config = CSVSourceConfig(directory=files, file_pattern="*.jsonl")
    return CSVLoader(tmp_path, db).load("x", config, "raw_x"), db


def _rows(db: Path) -> tuple[list[str], list[tuple]]:
    con = duckdb.connect(str(db), read_only=True)
    try:
        cur = con.execute(
            "SELECT * EXCLUDE (_dango_filename, _dango_file_mtime, _dango_loaded_at, "
            f"_dango_deleted, {ROW_KEY}) FROM raw_x.x ORDER BY id"
        )
        return [d[0] for d in cur.description], cur.fetchall()
    finally:
        con.close()


def test_keys_differing_in_case_in_one_record_keep_both_values(tmp_path: Path) -> None:
    result, db = _load(tmp_path, '{"id":1,"v":1,"V":2}\n{"id":2,"v":3,"V":4}\n')

    assert result["status"] == "success", result
    columns, rows = _rows(db)
    assert columns == ["id", "v", "V_1"]
    assert rows == [(1, 1, 2), (2, 3, 4)]


def test_keys_differing_in_case_across_records_keep_both_values(tmp_path: Path) -> None:
    result, db = _load(tmp_path, '{"id":1,"Name":"a"}\n{"id":2,"name":"b"}\n')

    assert result["status"] == "success", result
    columns, rows = _rows(db)
    assert columns == ["id", "Name", "name_1"]
    assert rows == [(1, "a", None), (2, None, "b")]


def test_nested_keys_differing_in_case_are_refused_by_name(tmp_path: Path) -> None:
    result, _db = _load(tmp_path, '{"id":1,"s":{"k":1,"K":2}}\n')

    assert result["status"] != "success"
    assert "a.jsonl" in str(result.get("error"))
