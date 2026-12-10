"""tests/unit/test_file_source_parsing.py

How a file source reads a file's contents (real DuckDB reads): ragged CSV rows, values past the
type-sampling window, non-UTF-8 text, Dango's reserved column names and files of blank lines.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.file_error_text import describe_file_error

GOOD = "".join(f"{i},n{i},c{i}\n" for i in range(200))


class Env:
    """A loader, a data directory and a warehouse in a temp folder."""

    def __init__(self, root: Path, pattern: str = "*.csv") -> None:
        self.db = root / "data" / "warehouse.duckdb"
        self.db.parent.mkdir(parents=True)
        self.dir = root / "files"
        self.dir.mkdir()
        self.loader = CSVLoader(root, self.db)
        self.config = CSVSourceConfig(directory=self.dir, file_pattern=pattern)

    def put(self, name: str, text: str | bytes) -> None:
        data = text.encode("utf-8") if isinstance(text, str) else text
        (self.dir / name).write_bytes(data)

    def sync(self, **kw: Any) -> dict[str, Any]:
        return self.loader.load("x", self.config, "raw_x", **kw)

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def columns(self) -> list[str]:
        return [r[0] for r in self.query("DESCRIBE raw_x.x") if not r[0].startswith("_dango_")]

    def count(self) -> int:
        return int(self.query("SELECT count(*) FROM raw_x.x")[0][0])


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.mark.unit
class TestRaggedCsvRows:
    @pytest.mark.parametrize(
        "ragged",
        ["id,name,city\n" + GOOD + "201,short\n", "id,name,city\n201,short\n" + GOOD],
        ids=["short-row-last", "short-row-first"],
    )
    def test_short_row_pads_with_null_and_keeps_the_columns(self, env: Env, ragged: str) -> None:
        env.put("a.csv", ragged)
        assert env.sync()["status"] == "success"
        assert env.columns() == ["id", "name", "city"]
        assert env.count() == 201
        assert env.query("SELECT city FROM raw_x.x WHERE id = 201") == [(None,)]

    def test_a_later_good_file_is_not_rejected(self, env: Env) -> None:
        env.put("a.csv", "id,name,city\n" + GOOD + "201,short\n")
        env.sync()
        env.put("b.csv", "id,name,city\n300,x,y\n")
        result = env.sync()
        assert result["status"] == "success", result
        assert env.count() == 202

    def test_row_with_extra_fields_fails_that_file_only(self, env: Env) -> None:
        env.put("a.csv", "id,name,city\n1,a,b\n")
        env.sync()
        env.put("b.csv", "id,name,city\n" + GOOD + "201,a,b,zzvalue\n")
        result = env.sync()
        assert result["status"] == "error"
        failed = result["failed_files"]
        assert [f["file"] for f in failed] == ["b.csv"]
        assert "more fields" in failed[0]["reason"]
        assert "zzvalue" not in result["error"]
        assert env.count() == 1

    def test_row_with_extra_fields_in_the_only_file_loads_nothing(self, env: Env) -> None:
        env.put("a.csv", "id,name,city\n" + GOOD + "201,a,b,extra\n")
        result = env.sync()
        assert result["status"] == "error"
        assert "a.csv" in result["error"]
        assert "more fields" in result["error"]

    def test_a_trailing_delimiter_on_every_line_still_loads(self, env: Env) -> None:
        env.put("a.csv", "id,name,city,\n" + "".join(f"{i},n{i},c{i},\n" for i in range(1, 50)))
        result = env.sync()
        assert result["status"] == "success", result
        assert env.columns() == ["id", "name", "city", "column3"]
        assert env.count() == 49

    def test_a_header_named_like_an_unnamed_column_loads(self, env: Env) -> None:
        env.put("a.csv", "a,column1\n1,2\n")
        assert env.sync()["status"] == "success"
        assert env.columns() == ["a", "column1"]

    def test_a_well_formed_file_is_read_as_it_always_was(self, env: Env) -> None:
        env.put("a.csv", "id,name\n1,x\n2,y\n")
        env.put("b.csv", "id,name,city\n" + GOOD + "201,short\n")
        env.sync()
        assert env.loader._padded_reads == {str(env.dir / "b.csv")}

    def test_headerless_file_is_not_taken_for_extra_fields(self, env: Env) -> None:
        env.put("a.csv", "1,2,3\n4,5,6\n")
        assert env.sync()["status"] == "success"
        assert env.count() == 2


@pytest.mark.unit
class TestValuesPastTheSampleWindow:
    def test_late_text_in_a_number_column_loads_as_text(self, env: Env) -> None:
        env.put("a.csv", "v\n" + "".join(f"{i}\n" for i in range(30000)) + "abc\n")
        result = env.sync()
        assert result["status"] == "success", result
        assert env.count() == 30001
        assert env.query("SELECT typeof(v) FROM raw_x.x LIMIT 1") == [("VARCHAR",)]

    def test_late_text_against_a_number_table_is_refused_not_raised(self, env: Env) -> None:
        env.put("a.csv", "v\n1\n2\n")
        env.sync()
        env.put("b.csv", "v\n" + "".join(f"{i}\n" for i in range(30000)) + "abc\n")
        result = env.sync()
        assert result["status"] == "error"
        assert "b.csv" in result["error"]
        assert "full-refresh" not in result["error"]
        assert env.count() == 2

    def test_late_text_loads_after_text_rows(self, env: Env) -> None:
        env.put("a.csv", "v\nx\ny\n")
        env.sync()
        env.put("b.csv", "v\n" + "".join(f"{i}\n" for i in range(30000)) + "abc\n")
        assert env.sync()["status"] == "success"
        assert env.count() == 30003

    def test_late_new_key_in_jsonl_is_loaded(self, tmp_path: Path) -> None:
        env = Env(tmp_path, "*.jsonl")
        env.put("a.jsonl", "".join(f'{{"id":{i}}}\n' for i in range(25000)) + '{"id":1,"k":2}\n')
        result = env.sync()
        assert result["status"] == "success", result
        assert env.columns() == ["id", "k"]
        assert env.query("SELECT k FROM raw_x.x WHERE k IS NOT NULL") == [(2,)]

    def test_late_new_key_against_an_existing_table_is_refused_not_raised(
        self, tmp_path: Path
    ) -> None:
        env = Env(tmp_path, "*.jsonl")
        env.put("a.jsonl", '{"id":1}\n')
        env.sync()
        env.put("b.jsonl", "".join(f'{{"id":{i}}}\n' for i in range(25000)) + '{"id":1,"k":2}\n')
        result = env.sync()
        assert result["status"] == "error"
        assert "b.jsonl" in result["error"]
        assert env.count() == 1


@pytest.mark.unit
class TestNonUtf8Text:
    def test_message_says_to_convert_to_utf8_and_offers_no_dango_option(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "a.csv"
        path.write_bytes("name\ncaf\xe9\n".encode("cp1252"))
        try:
            duckdb.connect().execute(f"SELECT * FROM read_csv_auto('{path}')")
        except duckdb.Error as exc:
            text = describe_file_error(exc)
        else:  # pragma: no cover - DuckDB reads cp1252 as UTF-8 only by accident
            raise AssertionError("expected a read error")
        assert "UTF-8" in text
        assert "convert" in text
        assert "encoding=" not in text and "ignore_errors" not in text


@pytest.mark.unit
class TestReservedColumnNames:
    @pytest.mark.parametrize("name", ["_dango_filename", "_DANGO_LOADED_AT", "_dango_other"])
    def test_message_asks_for_a_rename_not_for_removing_the_source(
        self, env: Env, name: str
    ) -> None:
        env.put("a.csv", f"{name},x\na,1\n")
        result = env.sync()
        assert result["status"] == "error"
        assert name in result["error"]
        assert "reserved" in result["error"]
        assert "dango source remove" not in result["error"]

    def test_other_files_still_load(self, env: Env) -> None:
        env.put("a.csv", "x\n1\n")
        env.put("b.csv", "_dango_filename,x\na,1\n")
        result = env.sync()
        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert env.count() == 1


@pytest.mark.unit
class TestFilesOfBlankLines:
    @pytest.mark.parametrize("blank", ["\n\n\n", "  \n\t\n", "﻿\n\n"], ids=["lf", "ws", "bom"])
    def test_blank_file_loads_no_rows_and_does_not_set_the_columns(
        self, env: Env, blank: str
    ) -> None:
        env.put("a.csv", blank)
        env.put("b.csv", "id,name\n1,x\n2,y\n")
        result = env.sync()
        assert result["status"] == "success", result
        assert env.columns() == ["id", "name"]
        assert env.count() == 2
        assert result["empty_files"] == ["a.csv"]

    def test_a_loaded_file_that_becomes_blank_is_named_and_keeps_its_rows(self, env: Env) -> None:
        env.put("a.csv", "id,name\n1,x\n2,y\n")
        env.sync()
        env.put("a.csv", "\n\n")
        result = env.sync()
        assert [f["file"] for f in result["failed_files"]] == ["a.csv"]
        assert "earlier rows were kept" in result["failed_files"][0]["reason"]
        assert env.count() == 2

    def test_only_a_blank_file_is_not_a_success(self, env: Env) -> None:
        env.put("a.csv", "\n\n\n")
        result = env.sync()
        assert result["status"] == "error"

    def test_blank_rows_with_a_header_are_still_data(self, env: Env) -> None:
        env.put("a.csv", "a,b\n,\n,\n")
        assert env.sync()["status"] == "success"
        assert env.columns() == ["a", "b"]
        assert env.count() == 2
