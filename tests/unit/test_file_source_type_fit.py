"""tests/unit/test_file_source_type_fit.py

A later file whose column type differs from the table's is loaded only when no value changes:
a cast that rounds, drops digits, drops a time or drops fields is a type mismatch (real DuckDB reads).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader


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

    def sync(self, **kw: Any) -> dict[str, Any]:
        return self.loader.load("x", self.config, "raw_x", **kw)

    def rows(self, column: str) -> list[Any]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return [
                r[0] for r in con.execute(f'SELECT "{column}" FROM raw_x.x ORDER BY 1').fetchall()
            ]
        finally:
            con.close()

    def type_of(self, column: str, table: str = "x") -> str:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            rows = con.execute(f"DESCRIBE raw_x.{table}").fetchall()
        finally:
            con.close()
        return str(next(r[1] for r in rows if r[0] == column))

    def query_one(self, sql: str) -> Any:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return con.execute(sql).fetchone()[0]
        finally:
            con.close()

    def files(self) -> list[str]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return sorted(
                Path(r[0]).name  # the OS's separators (Windows paths use backslashes)
                for r in con.execute("SELECT file_path FROM _dango_file_metadata").fetchall()
            )
        finally:
            con.close()


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _refused(result: dict[str, Any]) -> None:
    assert result["status"] == "error"
    assert "type mismatch" in result["error"]


LOSSY = [
    pytest.param("amount\n10\n20\n", "amount\n10.50\n0.99\n", [10, 20], id="double-into-bigint"),
    pytest.param("zip\n12345\n", "zip\n01234\n00501\n", [12345], id="leading-zeros"),
    pytest.param("n\n1\n2\n", "n\n2.9\n", [1, 2], id="decimal-into-int"),
]


@pytest.mark.unit
class TestLossyCastsAreMismatches:
    @pytest.mark.parametrize(("first", "second", "kept"), LOSSY)
    def test_later_sync_refuses_and_keeps_rows(
        self, env: Env, first: str, second: str, kept: list[Any]
    ) -> None:
        column = first.split("\n")[0]
        env.put("a.csv", first)
        assert env.sync()["status"] == "success"
        env.put("b.csv", second)
        _refused(env.sync())
        assert env.rows(column) == kept
        assert env.files() == ["a.csv"]

    def test_timestamp_into_date_refused(self, env: Env) -> None:
        env.put("a.csv", "d\n2026-01-01\n")
        env.sync()
        env.put("b.csv", "d\n2026-01-02 23:59:59\n")
        _refused(env.sync())
        assert len(env.rows("d")) == 1

    def test_later_sync_with_the_flag_still_refused(self, env: Env) -> None:
        env.put("a.csv", "amount\n10\n20\n")
        env.sync()
        env.put("b.csv", "amount\n10.50\n")
        _refused(env.sync(allow_schema_changes=True))
        assert env.rows("amount") == [10, 20]

    def test_error_text_names_the_column_and_never_a_value(self, env: Env) -> None:
        env.put("a.csv", "zip\n12345\n")
        env.sync()
        env.put("b.csv", "zip\n01234\n")
        error = env.sync()["error"]
        assert "'zip'" in error and "b.csv" in error
        assert "01234" not in error

    def test_updated_file_that_turns_lossy_is_refused(self, env: Env) -> None:
        env.put("a.csv", "n\n1\n2\n")
        env.sync()
        env.put("a.csv", "n\n1\n2.5\n3\n")
        _refused(env.sync())
        assert env.rows("n") == [1, 2]

    @pytest.mark.parametrize(
        ("first", "second", "pattern"),
        [
            pytest.param(
                '[{"id":1,"addr":{"city":"x"}}]',
                '[{"id":2,"addr":{"city":"y","zip":"1"}}]',
                "*.json",
                id="struct-with-new-field",
            ),
            pytest.param(
                '[{"id":1,"a":[{"c":"x"}]}]',
                '[{"id":2,"a":[{"c":"y","z":"1"}]}]',
                "*.json",
                id="list-of-structs-with-new-field",
            ),
        ],
    )
    def test_json_field_the_table_lacks_is_refused(
        self, tmp_path: Path, first: str, second: str, pattern: str
    ) -> None:
        env = Env(tmp_path, pattern)
        env.put("a.json", first)
        assert env.sync()["status"] == "success"
        env.put("b.json", second)
        _refused(env.sync())
        assert env.rows("id") == [1]


@pytest.mark.unit
class TestLosslessCastsStillLoad:
    @pytest.mark.parametrize(
        ("first", "second", "column", "count"),
        [
            pytest.param("n\n1\n2\n", "n\n10.0\n", "n", 3, id="whole-doubles-into-bigint"),
            pytest.param("d\n2026-01-01\n", "d\n2026-01-02 00:00:00\n", "d", 2, id="midnight"),
            pytest.param("v\nabc\nx1\n", "v\n5\n6\n", "v", 4, id="numbers-into-text"),
            pytest.param("n\n1.5\n2.5\n", "n\n3\n4\n", "n", 4, id="bigint-into-double"),
        ],
    )
    def test_value_survives_the_round_trip(
        self, env: Env, first: str, second: str, column: str, count: int
    ) -> None:
        env.put("a.csv", first)
        env.sync()
        env.put("b.csv", second)
        result = env.sync()
        assert result["status"] == "success", result
        assert len(env.rows(column)) == count

    def test_struct_with_fewer_fields_loads(self, tmp_path: Path) -> None:
        env = Env(tmp_path, "*.json")
        env.put("a.json", '[{"id":1,"addr":{"city":"x","zip":"1"}}]')
        env.sync()
        env.put("b.json", '[{"id":2,"addr":{"city":"y"}}]')
        assert env.sync()["status"] == "success"
        assert env.rows("id") == [1, 2]


@pytest.mark.unit
class TestNewTableTakesTheTypeEveryFileFits:
    """A table made in this run takes one type per column: text when the CSV files disagree."""

    @pytest.mark.parametrize("flag", [False, True])
    def test_same_batch_loads_every_file_exactly(self, tmp_path: Path, flag: bool) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "amount\n10\n20\n")
        env.put("b.csv", "amount\n10.50\n0.99\n")
        assert env.sync(allow_schema_changes=flag)["status"] == "success"
        assert env.type_of("amount") == "DOUBLE"  # every value is exact in a DOUBLE
        assert env.rows("amount") == [0.99, 10.0, 10.5, 20.0]
        assert env.files() == ["a.csv", "b.csv"]

    def test_leading_zeros_widen_to_text(self, env: Env) -> None:
        env.put("a.csv", "zip\n12345\n")
        env.put("b.csv", "zip\n01234\n00501\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("zip") == "VARCHAR"
        assert env.rows("zip") == ["00501", "01234", "12345"]

    def test_date_and_timestamp_load_as_timestamp(self, env: Env) -> None:
        env.put("a.csv", "d\n2026-01-01\n")
        env.put("b.csv", "d\n2026-01-02 23:59:59\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("d") == "TIMESTAMP"
        assert [str(d) for d in env.rows("d")] == ["2026-01-01 00:00:00", "2026-01-02 23:59:59"]

    def test_struct_gets_the_fields_of_every_file(self, tmp_path: Path) -> None:
        env = Env(tmp_path, "*.json")
        env.put("a.json", '[{"id":1,"addr":{"city":"x"}}]')
        env.put("b.json", '[{"id":2,"addr":{"city":"y","zip":"1"}}]')
        assert env.sync()["status"] == "success"
        assert "zip" in env.type_of("addr")
        assert env.query_one("SELECT addr.zip FROM raw_x.x WHERE id = 2") == "1"

    def test_files_that_fit_leave_the_types_alone(self, env: Env) -> None:
        env.put("a.csv", "n\n1\n2\n")
        env.put("b.csv", "n\n10\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("n") == "BIGINT"

    def test_a_whole_number_written_as_a_decimal_gives_double(self, env: Env) -> None:
        env.put("a.csv", "n\n1\n2\n")
        env.put("b.csv", "n\n10.0\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("n") == "DOUBLE"
        assert env.rows("n") == [1.0, 2.0, 10.0]

    def test_a_table_that_holds_rows_is_never_widened(self, env: Env) -> None:
        env.put("a.csv", "amount\n10\n20\n")
        env.sync()
        env.put("b.csv", "amount\n10.50\n")
        _refused(env.sync())
        assert env.type_of("amount") == "BIGINT"

    def test_the_refusal_names_full_refresh_and_a_full_refresh_build_loads_all(
        self, env: Env
    ) -> None:
        env.put("a.csv", "amount\n10\n20\n")
        env.sync()
        env.put("b.csv", "amount\n10.50\n0.99\n")
        refused = env.sync()
        _refused(refused)
        assert "dango sync x --full-refresh" in refused["error"]
        build = "x_build_1_pre_refresh_backup"
        result = env.loader.load("x", env.config, "raw_x", table_name=build, record_as=build)
        assert result["status"] == "success", result
        assert env.type_of("amount", build) == "DOUBLE"
        assert env.query_one(f"SELECT count(*) FROM raw_x.{build}") == 4
        assert env.rows("amount") == [10, 20]  # the live table is untouched

    def test_plus_sign_is_not_a_change(self, env: Env) -> None:
        env.put("a.csv", "n\n1\n2\n")
        env.sync()
        env.put("b.csv", "n\n+5\n")
        assert env.sync()["status"] == "success"
        assert env.rows("n") == [1, 2, 5]
