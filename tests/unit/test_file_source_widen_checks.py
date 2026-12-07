"""tests/unit/test_file_source_widen_checks.py

A new table's column whose files disagree is text in every file; a JSON file with a late value is
read in full so no late key is dropped; a full refresh that changes a live column's type says so.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader

ROWS = 25000


class Env:
    """A loader, a data directory and a warehouse in a temp folder."""

    def __init__(self, root: Path, pattern: str = "*") -> None:
        self.db = root / "data" / "warehouse.duckdb"
        self.db.parent.mkdir(parents=True)
        self.dir = root / "files"
        self.dir.mkdir()
        self.loader = CSVLoader(root, self.db)
        self.config = CSVSourceConfig(directory=self.dir, file_pattern=pattern)

    def put(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")

    def sync(self, **kw: Any) -> dict[str, Any]:
        return self.loader.load("x", self.config, "raw_x", **kw)

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def type_of(self, column: str, table: str = "x") -> str:
        rows = self.query(f"DESCRIBE raw_x.{table}")
        return str(next(r[1] for r in rows if r[0] == column))


@pytest.mark.unit
class TestJsonLateValueKeepsLateKeys:
    def _lines(self, late: dict[str, Any]) -> str:
        rows = [{"id": i, "v": i} for i in range(ROWS)] + [late]
        return "\n".join(json.dumps(r) for r in rows) + "\n"

    def test_a_late_fraction_and_a_late_new_key_both_load(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.jsonl", self._lines({"id": 99, "v": 1.5, "extra": "KEEP"}))
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "DOUBLE"  # JSON values carry their own type: read in full
        assert env.query("SELECT extra FROM raw_x.x WHERE v = 1.5") == [("KEEP",)]

    def test_a_late_fraction_and_a_late_struct_field_both_load(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        rows = [{"id": i, "s": {"a": i}} for i in range(ROWS)]
        rows.append({"id": 99, "s": {"a": 1, "z": "KEEP"}, "v": 1.5})
        rows = [{**r, "v": 1} if "v" not in r else r for r in rows]
        env.put("a.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
        assert env.sync()["status"] == "success"
        assert env.query("SELECT s.z FROM raw_x.x WHERE v = 1.5") == [("KEEP",)]

    def test_a_late_fraction_alone_still_keeps_the_type(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.jsonl", self._lines({"id": 99, "v": 1.5}))
        assert env.sync()["status"] == "success"
        assert env.query("SELECT count(*) FROM raw_x.x WHERE v = 1.5") == [(1,)]


@pytest.mark.unit
class TestUnionTypeFitsEarlierFiles:
    @pytest.mark.parametrize(
        ("first", "second", "name", "expected"),
        [
            ("v\n1\n2\n", "v\n2026-01-01\n", "csv", {"1", "2", "2026-01-01"}),
            ("v\n1\n2\n", "v\n10:30:00\n", "csv", {"1", "2", "10:30:00"}),
            (
                "v\n9007199254740993\n",
                "v\n0.5\n",
                "csv",
                {"9007199254740993", "0.5"},
            ),
        ],
    )
    def test_the_first_file_loads_and_the_column_is_text(
        self, tmp_path: Path, first: str, second: str, name: str, expected: set[str]
    ) -> None:
        env = Env(tmp_path)
        env.put(f"a.{name}", first)
        env.put(f"b.{name}", second)
        result = env.sync()
        assert result["status"] == "success"
        assert env.type_of("v") == "VARCHAR"
        assert {str(r[0]) for r in env.query("SELECT v FROM raw_x.x")} == expected

    def test_a_later_sync_loads_a_new_file_into_the_widened_table(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        env.put("b.csv", "v\n2026-01-01\n")
        assert env.sync()["status"] == "success"
        env.put("c.csv", "v\nhello\n")
        assert env.sync()["status"] == "success"
        assert env.query("SELECT count(*) FROM raw_x.x") == [(4,)]

    def test_whole_numbers_and_a_decimal_load_as_text(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        env.put("b.csv", "v\n1.5\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "VARCHAR"
        assert sorted(r[0] for r in env.query("SELECT v FROM raw_x.x")) == ["1", "1.5", "2"]

    def test_a_json_list_after_a_json_number_is_refused_by_name(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.jsonl", '{"v": 1}\n')
        env.put("b.jsonl", '{"v": [1, 2]}\n')
        result = env.sync()
        assert result["status"] == "error"
        assert "b.jsonl" in result["error"]
        assert env.query("SELECT v FROM raw_x.x") == [(1,)]


@pytest.mark.unit
class TestTypeChangeNotice:
    def test_a_widened_column_is_named_when_it_is_made(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id\n1\n")
        env.put("b.csv", "id\nzz\n")
        result = env.sync()
        shown = capsys.readouterr().out
        assert result["status"] == "success"
        assert "Column id is text" in shown
        assert "type_changes" not in result

    def test_a_full_refresh_build_lists_the_live_columns_whose_type_changed(
        self, tmp_path: Path
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id\n1\n")
        assert env.sync()["status"] == "success"
        env.put("b.csv", "id\nzz\n")
        assert env.sync()["status"] == "error"
        result = env.sync(table_name="x_build", record_as="x_build")
        assert result["status"] == "success"
        assert result["type_changes"] == ["id: BIGINT -> VARCHAR"]

    def test_a_build_that_keeps_every_live_type_lists_nothing(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id\n1\n")
        assert env.sync()["status"] == "success"
        result = env.sync(table_name="x_build", record_as="x_build")
        assert "type_changes" not in result


@pytest.mark.unit
class TestShapeAndGate:
    def test_a_trailing_delimiter_with_a_short_row_is_not_an_extra_field(
        self, tmp_path: Path
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id,name,\n1,a,\n2,b\n3,c,\n")
        result = env.sync()
        assert result["status"] == "success"
        assert env.query("SELECT count(*) FROM raw_x.x") == [(3,)]

    def test_a_real_long_row_is_still_refused(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id,name,\n1,a,\n2,b\n3,c,d\n")
        result = env.sync()
        assert result["status"] == "error"

    def test_a_late_fraction_in_a_file_with_blank_lines_is_kept(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        # every other line blank: about 31,000 bytes, but more than 20,480 rows
        text = "v\n" + "".join(f"{i % 10}\n\n" for i in range(10300)) + "2.5\n"
        assert len(text.encode()) < 40960
        env.put("a.csv", text)
        assert env.sync()["status"] == "success"
        assert env.query("SELECT count(*) FROM raw_x.x WHERE v = '2.5'") == [(1,)]
