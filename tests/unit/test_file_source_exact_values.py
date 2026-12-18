"""tests/unit/test_file_source_exact_values.py

Every loaded value is the file's own value: a column whose files do not all fit one type is text.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader

ROWS = 25000  # past DuckDB's 20,480-row type sample
BIG_IDS = [9007199254740993 + 2 * i for i in range(ROWS)]  # above 2^53: DOUBLE cannot hold them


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
        # bytes as given: write_text would write CRLF line ends on Windows
        (self.dir / name).write_bytes(text.encode("utf-8"))

    def sync(self, **kw: Any) -> dict[str, Any]:
        return self.loader.load("x", self.config, "raw_x", **kw)

    def build(self) -> dict[str, Any]:
        """Load the way a full refresh does: into a build table beside the live one."""
        return self.sync(table_name="x_build", record_as="x_build")

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def type_of(self, column: str, table: str = "x") -> str:
        rows = self.query(f"DESCRIBE raw_x.{table}")
        return str(next(r[1] for r in rows if r[0] == column))

    def values(self, column: str, table: str = "x") -> list[str | None]:
        """The column's values as text, in file order (one file's rows after another's)."""
        rows = self.query(
            f'SELECT CAST("{column}" AS VARCHAR) FROM raw_x.{table} ORDER BY _dango_filename, rowid'
        )
        return [r[0] for r in rows]


def lines(header: str, values: list[Any]) -> str:
    return header + "\n" + "".join(f"{v}\n" for v in values)


@pytest.mark.unit
class TestNumbersDoubleCannotHold:
    """Whole numbers above 2^53 are never rounded, on any path (review r3 H1)."""

    @pytest.mark.parametrize("late", ["12345678901234567891", "18446744073709551615"])
    def test_a_late_number_too_big_for_bigint_stays_exact(self, tmp_path: Path, late: str) -> None:
        env = Env(tmp_path)
        values = [*range(ROWS), late]
        env.put("a.csv", lines("v", values))
        assert env.sync()["status"] == "success"
        assert env.values("v") == [str(v) for v in values]

    def test_a_later_file_of_twenty_digit_ids_stays_exact(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        env.put("b.csv", "v\n12345678901234567891\n12345678901234567893\n")
        assert env.sync()["status"] == "success"
        assert env.values("v") == ["1", "2", "12345678901234567891", "12345678901234567893"]

    def test_a_full_refresh_with_twenty_digit_ids_stays_exact(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        assert env.sync()["status"] == "success"
        env.put("b.csv", "v\n12345678901234567891\n12345678901234567893\n")
        assert env.sync()["status"] == "error"
        assert env.build()["status"] == "success"
        assert env.values("v", "x_build") == [
            "1",
            "2",
            "12345678901234567891",
            "12345678901234567893",
        ]

    @pytest.mark.parametrize("name", ["a.csv", "0.csv"])
    def test_one_late_fraction_does_not_change_the_big_ids(self, tmp_path: Path, name: str) -> None:
        env = Env(tmp_path)
        env.put("b.csv", "v\n1\n2\n")
        env.put(name, lines("v", [*BIG_IDS, "0.5"]))
        assert env.sync()["status"] == "success"
        expected = {"1", "2", "0.5", *(str(i) for i in BIG_IDS)}
        assert set(env.values("v")) == expected

    @pytest.mark.parametrize("size", [3, ROWS])
    def test_jsonl_big_ids_with_a_fraction_stay_exact(self, tmp_path: Path, size: int) -> None:
        env = Env(tmp_path)
        ids = BIG_IDS[:size]
        rows = [{"id": i, "v": v} for i, v in enumerate(ids)] + [{"id": -1, "v": 0.5}]
        env.put("a.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
        assert env.sync()["status"] == "success"
        got = dict(env.query("SELECT id, CAST(v AS VARCHAR) FROM raw_x.x"))
        assert got[0] == str(ids[0])
        assert got[size - 1] == str(ids[size - 1])
        assert got[-1] == "0.5"


@pytest.mark.unit
class TestMixedFilesLoadExactly:
    """Files that disagree on a column's type load a type that holds every value unchanged."""

    @pytest.mark.parametrize(
        ("first", "second", "kind", "loaded"),
        [
            (["10", "20"], ["10.50", "1.25"], "DOUBLE", ["10.0", "20.0", "10.5", "1.25"]),
            (
                ["2026-01-01"],
                ["2026-01-02 10:30:00"],
                "TIMESTAMP",
                ["2026-01-01 00:00:00", "2026-01-02 10:30:00"],
            ),
        ],
    )
    @pytest.mark.parametrize("order", ["a.csv", "0.csv"])
    def test_every_value_is_the_value_of_the_file(
        self,
        tmp_path: Path,
        first: list[str],
        second: list[str],
        kind: str,
        loaded: list[str],
        order: str,
    ) -> None:
        env = Env(tmp_path)
        env.put("b.csv", lines("v", first))
        env.put(order, lines("v", second))
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == kind
        assert sorted(str(v) for v in env.values("v")) == sorted(loaded)

    def test_a_late_fraction_in_a_lone_file_is_not_rounded(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        values = [*range(ROWS), "2.5"]
        env.put("a.csv", lines("v", values))
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "DOUBLE"
        assert env.values("v") == [str(float(v)) for v in values]

    def test_a_late_time_in_a_date_column_is_kept(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        values = ["2026-01-01"] * ROWS + ["2026-01-02 10:30:00"]
        env.put("a.csv", lines("d", values))
        assert env.sync()["status"] == "success"
        assert env.type_of("d") == "TIMESTAMP"
        assert env.values("d") == ["2026-01-01 00:00:00"] * ROWS + ["2026-01-02 10:30:00"]

    def test_a_later_file_into_a_text_column_keeps_its_text(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\nzz\n")
        assert env.sync()["status"] == "success"
        env.put("b.csv", "v\n1.50\n2.25\n")
        assert env.sync()["status"] == "success"
        assert env.values("v") == ["zz", "1.50", "2.25"]


@pytest.mark.unit
class TestOneBadFileDoesNotBlameAGoodOne:
    """A late value in one file and a decimal in another (review r3 M1)."""

    def _put(self, env: Env) -> None:
        env.put("a.csv", "v\n1\n2\n")
        env.put("b.csv", lines("v", [*range(30000), "N/A"]))
        env.put("c.csv", "v\n10.5\n")

    def test_the_first_sync_loads_every_file_exactly(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        self._put(env)
        assert env.sync()["status"] == "success"
        values = env.values("v")
        assert values[:2] == ["1", "2"]
        assert values[-1] == "10.5"
        assert "N/A" in values

    def test_a_full_refresh_build_loads_every_file_exactly(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        assert env.sync()["status"] == "success"
        self._put(env)
        assert env.build()["status"] == "success"
        assert env.values("v", "x_build")[-1] == "10.5"


@pytest.mark.unit
class TestNewColumnWithTheFlag:
    """--allow-schema-changes: a new column that two files type differently (review r3 M2)."""

    @pytest.mark.parametrize(
        ("column", "first", "second", "loaded"),
        [
            ("amount", "10.5", "7", "7.0"),  # DOUBLE: every value is exact in it
            ("zip", "01234", "12345", "12345"),
            ("t", "2026-01-02 10:30:00", "2026-01-03", "2026-01-03 00:00:00"),  # TIMESTAMP
        ],
    )
    def test_no_value_is_converted(
        self, tmp_path: Path, column: str, first: str, second: str, loaded: str
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id\n1\n")
        assert env.sync()["status"] == "success"
        env.put("b.csv", f"id,{column}\n2,{first}\n")
        env.put("c.csv", f"id,{column}\n3,{second}\n")
        result = env.sync(allow_schema_changes=True)
        got = dict(env.query(f"SELECT id, CAST({column} AS VARCHAR) FROM raw_x.x"))
        assert result["status"] == "success"
        assert got == {1: None, 2: first, 3: loaded}


@pytest.mark.unit
class TestTypeChangeLines:
    def test_a_build_names_a_changed_column_when_the_odd_file_sorts_first(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id\n9\n10\n")
        assert env.sync()["status"] == "success"
        env.put("0.csv", "id\nzz\n")
        capsys.readouterr()
        result = env.build()
        shown = capsys.readouterr().out
        assert result["status"] == "success"
        assert result["type_changes"] == ["id: BIGINT -> VARCHAR"]
        assert shown.count("Column type changed") == 1

    def test_a_struct_key_that_looks_like_markup_is_printed_safely(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.jsonl", '{"s": {"a": 1}}\n')
        assert env.sync()["status"] == "success"
        env.put("b.jsonl", '{"s": {"a": 2, "[/yellow]": 3}}\n')
        capsys.readouterr()
        assert env.build()["status"] == "success"
        shown = capsys.readouterr().out
        assert "Column type changed" in shown
        assert "[/yellow]" in shown

    def test_three_types_in_one_column_give_one_text_column(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n")
        assert env.sync()["status"] == "success"
        env.put("b.csv", "v\n10.50\n")
        env.put("c.csv", "v\nzz\n")
        capsys.readouterr()
        result = env.build()
        shown = capsys.readouterr().out
        assert result["type_changes"] == ["v: BIGINT -> VARCHAR"]
        assert env.values("v", "x_build") == ["1", "10.50", "zz"]
        assert "DOUBLE" not in shown


@pytest.mark.unit
class TestJsonNumbersAreNotWidened:
    """JSON values carry their own types: a file of another number type is refused by name."""

    def test_a_decimal_file_after_a_whole_number_file_is_refused(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.jsonl", '{"v": 1}\n{"v": 2}\n')
        env.put("b.jsonl", '{"v": 1.5}\n')
        result = env.sync()
        assert result["status"] == "error"
        assert "b.jsonl" in result["error"]
        assert env.values("v") == ["1", "2"]


@pytest.mark.unit
class TestTextThatAlreadyLoadedExactly:
    """Pairs DuckDB itself already reads as text keep loading exactly."""

    @pytest.mark.parametrize(
        ("first", "second"),
        [(["12345"], ["01234"]), (["1"], ["+5"]), (["1", "2"], ["N/A"])],
    )
    def test_every_value_is_the_text_of_the_file(
        self, tmp_path: Path, first: list[str], second: list[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", lines("v", first))
        env.put("b.csv", lines("v", second))
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "VARCHAR"
        assert env.values("v") == first + second


@pytest.mark.unit
class TestLateTextInATypedColumn:
    """A value past the sample that is not a date, true/false or time makes the column text."""

    @pytest.mark.parametrize(
        ("early", "late"),
        [("2026-01-01", "soon"), ("true", "2"), ("10:30:00", "25:00:00")],
    )
    def test_a_lone_file_loads_every_value_as_written(
        self, tmp_path: Path, early: str, late: str
    ) -> None:
        env = Env(tmp_path)
        values = [early] * ROWS + [late]
        env.put("a.csv", lines("v", values))
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "VARCHAR"
        assert env.values("v") == values


@pytest.mark.unit
class TestLateQuotedValue:
    """A file whose first quoted value is past the sample is read with that quote character."""

    @pytest.mark.parametrize(
        ("written", "value", "kind"),
        [('"1,234"', "1,234", "VARCHAR"), ('"line1\nline2"', "line1\nline2", "VARCHAR")],
    )
    def test_the_quoted_value_loads_as_one_value(
        self, tmp_path: Path, written: str, value: str, kind: str
    ) -> None:
        env = Env(tmp_path)
        body = "".join(f"{i},{i},k\n" for i in range(ROWS))
        env.put("a.csv", "id,v,w\n" + body + f"{ROWS},{written},k\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == kind
        assert env.query("SELECT count(*) FROM raw_x.x") == [(ROWS + 1,)]
        assert env.query(f"SELECT v, w FROM raw_x.x WHERE id = {ROWS}") == [(value, "k")]

    def test_a_file_name_with_braces_is_read_with_the_late_quote(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        body = "".join(f"{i},{i},k\n" for i in range(ROWS))
        env.put("a{1}.csv", "id,v,w\n" + body + f'{ROWS},"1,234",k\n')
        assert env.sync()["status"] == "success"
        assert env.query(f"SELECT v, w FROM raw_x.x WHERE id = {ROWS}") == [("1,234", "k")]


@pytest.mark.unit
class TestLateJsonKeyInABatch:
    """A key first seen past the sample is treated like the same key early in the file."""

    @pytest.mark.parametrize("at", [3, ROWS])
    def test_the_batch_is_refused_naming_the_file(self, tmp_path: Path, at: int) -> None:
        env = Env(tmp_path, "*.jsonl")
        env.put("a.jsonl", '{"id": 1}\n')
        rows = [{"id": i} for i in range(ROWS + 1)]
        rows[at] = {"id": at, "extra": "KEEP"}
        env.put("b.jsonl", "".join(json.dumps(r) + "\n" for r in rows))
        result = env.sync()
        assert result["status"] == "error"
        assert "b.jsonl" in result["error"]
        assert "extra" in result["error"]


@pytest.mark.unit
class TestTheTypeEveryFileAgreesOn:
    def test_a_file_with_no_value_in_the_column_does_not_make_it_text(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", "id,v\n1,\n2,\n")
        env.put("b.csv", "id,v\n3,5\n")
        assert env.sync()["status"] == "success"
        assert env.type_of("v") == "BIGINT"
        assert env.values("v") == [None, None, "5"]

    def test_a_file_that_is_not_text_has_no_vote(self, tmp_path: Path) -> None:
        # b.csv is left out (a column name holds a control character): its 1.5 must not
        # change the type the readable file gets
        env = Env(tmp_path)
        env.put("a.csv", "v\n1\n2\n")
        env.put("b.csv", "v,\x01x\n1.5,1\n")
        result = env.sync()
        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert env.type_of("v") == "BIGINT"
        assert env.values("v") == ["1", "2"]

    def test_a_late_leading_zero_makes_the_column_text(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        values = [*range(1, ROWS), "007"]
        env.put("a.csv", lines("v", values))
        assert env.sync()["status"] == "success"
        assert env.values("v") == [str(v) for v in values]

    @pytest.mark.parametrize("late", ["007.5", "-07.5"])
    def test_a_late_leading_zero_in_a_decimal_column_makes_it_text(
        self, tmp_path: Path, late: str
    ) -> None:
        env = Env(tmp_path)
        values = [f"{i}.5" for i in range(1, ROWS)] + [late]
        env.put("a.csv", lines("v", values))
        assert env.sync()["status"] == "success"
        assert env.values("v") == values

    @pytest.mark.parametrize(("big", "small"), [("a.csv", "b.csv"), ("b.csv", "a.csv")])
    def test_a_late_odd_value_makes_the_column_text_in_every_file(
        self, tmp_path: Path, big: str, small: str
    ) -> None:
        env = Env(tmp_path)
        values = ["true"] * ROWS + ["2"]
        env.put(big, lines("v", values))
        env.put(small, "v\nTRUE\nFalse\n")
        assert env.sync()["status"] == "success"
        expected = {big: values, small: ["TRUE", "False"]}
        assert env.values("v") == expected["a.csv"] + expected["b.csv"]


@pytest.mark.unit
class TestNewJsonColumnWithTheFlag:
    def test_a_decimal_in_a_new_whole_number_column_is_refused_not_rounded(
        self, tmp_path: Path
    ) -> None:
        env = Env(tmp_path, "*.jsonl")
        env.put("a.jsonl", '{"id": 1}\n')
        assert env.sync()["status"] == "success"
        env.put("b.jsonl", '{"id": 2, "n": 1}\n')
        env.put("c.jsonl", '{"id": 3, "n": 1.5}\n')
        result = env.sync(allow_schema_changes=True)
        assert result["status"] == "error"
        assert "'c.jsonl'" in result["error"]
        assert env.query("SELECT id, n FROM raw_x.x ORDER BY id") == [(1, None), (2, 1)]


class _FailingAlter:
    """A connection whose ALTER TABLE fails, as a disk error would."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self._conn = conn

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.lstrip().upper().startswith("ALTER TABLE"):
            raise duckdb.IOException("injected")
        return self._conn.execute(sql, *args)


@pytest.mark.unit
class TestAFailedTypeChangeFailsTheLoad:
    def test_the_load_is_not_reported_as_loaded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real = CSVLoader._set_column_types

        def failing(self: CSVLoader, conn: Any, table: str, settled: dict[str, str]) -> None:
            real(self, cast(duckdb.DuckDBPyConnection, _FailingAlter(conn)), table, settled)

        monkeypatch.setattr(CSVLoader, "_set_column_types", failing)
        env = Env(tmp_path)
        env.put("a.csv", "id,v\n,z\n")  # no id: DuckDB types the column as text
        env.put("b.csv", "id,v\n3,y\n")
        with pytest.raises(duckdb.IOException):
            env.sync()
        tables = env.query(
            "SELECT table_name FROM information_schema.tables WHERE table_name = 'x'"
        )
        assert tables == [] or env.query("SELECT count(*) FROM raw_x.x") == [(0,)]
