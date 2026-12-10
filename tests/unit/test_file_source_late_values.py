"""tests/unit/test_file_source_late_values.py

Values past DuckDB's 20,480-row type sample that DuckDB converts without an error (a fraction in
a whole-number column, a time in a date column) change the data: the file's column is read as text.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader

ROWS = 25000


class Env:
    """A loader, a data directory and a warehouse in a temp folder."""

    def __init__(self, root: Path, pattern: str = "*.csv") -> None:
        self.db = root / "data" / "warehouse.duckdb"
        self.db.parent.mkdir(parents=True)
        self.dir = root / "files"
        self.dir.mkdir()
        self.loader = CSVLoader(root, self.db)
        self.config = CSVSourceConfig(directory=self.dir, file_pattern=pattern)

    def put(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")

    def sync(self) -> dict[str, Any]:
        return self.loader.load("x", self.config, "raw_x")

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def type_of(self, column: str) -> str:
        return str(next(r[1] for r in self.query("DESCRIBE raw_x.x") if r[0] == column))


def _numbers(late: str) -> str:
    return "v\n" + "".join(f"{i}\n" for i in range(ROWS)) + late + "\n"


@pytest.mark.unit
class TestLateFractions:
    def test_csv_first_file_keeps_the_fraction(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", _numbers("2.5"))
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "DOUBLE"  # every value is exact in a DOUBLE
        assert env.query("SELECT count(*) FROM raw_x.x WHERE v = 2.5") == [(1,)]
        assert env.query("SELECT count(*), sum(v) FROM raw_x.x WHERE v <> 2.5") == [
            (ROWS, ROWS * (ROWS - 1) // 2)
        ]

    def test_csv_later_file_is_refused_not_rounded(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        env.sync()
        env.put("b.csv", _numbers("2.5"))
        result = env.sync()
        assert result["status"] == "error"
        assert "type mismatch" in result["error"]
        assert env.query("SELECT count(*) FROM raw_x.x") == [(2,)]

    def test_csv_new_table_reads_a_column_with_a_late_fraction_as_double(
        self, tmp_path: Path
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        env.put("b.csv", _numbers("2.5"))
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "DOUBLE"
        assert env.query("SELECT count(*) FROM raw_x.x WHERE v = 2.5") == [(1,)]

    def test_jsonl_late_fraction_is_kept(self, tmp_path: Path) -> None:
        env = Env(tmp_path, "*.jsonl")
        lines = "".join(f'{{"id":{i},"s":"x"}}\n' for i in range(ROWS))
        env.put("a.jsonl", lines + '{"id":1.5,"s":"y"}\n')
        assert env.sync()["status"] == "success"
        assert env.type_of("id") == "DOUBLE"
        assert env.query("SELECT count(*) FROM raw_x.x WHERE id = 1.5") == [(1,)]
        assert env.query("SELECT count(*) FROM raw_x.x WHERE s = 'y'") == [(1,)]

    def test_late_time_in_a_date_column_is_kept(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        body = "d,n\n" + "".join(f"2026-01-01,{i}\n" for i in range(ROWS))
        env.put("a.csv", body + "2026-01-02 10:30:00,5\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("d") == "TIMESTAMP"  # ISO dates gain only a midnight time
        assert env.query("SELECT count(*) FROM raw_x.x WHERE d = '2026-01-02 10:30:00'") == [(1,)]
        assert env.query("SELECT count(*) FROM raw_x.x WHERE d = '2026-01-01 00:00:00'") == [
            (ROWS,)
        ]

    def test_whole_numbers_and_dates_stay_as_they_are(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        body = "d,n\n" + "".join(f"2026-01-01,{i}\n" for i in range(ROWS))
        env.put("a.csv", body)
        assert env.sync()["status"] == "success"
        assert env.type_of("d") == "DATE"
        assert env.type_of("n") == "BIGINT"
        assert env.loader._text_columns == {}
