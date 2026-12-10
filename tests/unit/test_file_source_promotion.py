"""tests/unit/test_file_source_promotion.py

A new table's CSV column whose files disagree between whole numbers and decimals is DOUBLE only
when every value of every file (past DuckDB's 20,480-row sample too) is the same number in a
DOUBLE; a date column with date-and-times is TIMESTAMP only when every value is an ISO date or
date-and-time that a TIMESTAMP holds unchanged. Anything else is text, exactly as written.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader

ROWS = 25000  # past DuckDB's 20,480-row type sample
TWO_53 = 9007199254740992


class Env:
    """A loader, a data directory and a warehouse in a temp folder."""

    def __init__(self, root: Path) -> None:
        self.db = root / "data" / "warehouse.duckdb"
        self.db.parent.mkdir(parents=True)
        self.dir = root / "files"
        self.dir.mkdir()
        self.loader = CSVLoader(root, self.db)
        self.config = CSVSourceConfig(directory=self.dir, file_pattern="*.csv")

    def put(self, name: str, values: list[Any], header: str = "v") -> None:
        text = header + "\n" + "".join(f"{v}\n" for v in values)
        (self.dir / name).write_text(text, encoding="utf-8")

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

    def type_of(self, column: str = "v", table: str = "x") -> str:
        rows = self.query(f"DESCRIBE raw_x.{table}")
        return str(next(r[1] for r in rows if r[0] == column))

    def values(self, column: str = "v", table: str = "x") -> list[Any]:
        """The column's values in file order (one file's rows after another's)."""
        rows = self.query(f'SELECT "{column}" FROM raw_x.{table} ORDER BY _dango_filename, rowid')
        return [r[0] for r in rows]


@pytest.mark.unit
class TestNumbersThatFitADoubleExactly:
    @pytest.mark.parametrize("decimal_file", ["b.csv", "0.csv"])
    def test_whole_numbers_and_decimals_give_double(
        self, tmp_path: Path, decimal_file: str
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [10, 20, -3])
        env.put(decimal_file, ["10.50", "0.99", "-0.25"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        values = env.values()
        expected = {"a.csv": [10.0, 20.0, -3.0], decimal_file: [10.5, 0.99, -0.25]}
        assert values == expected[min(expected)] + expected[max(expected)]

    def test_a_whole_number_written_as_a_decimal_gives_double(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put("b.csv", ["10.0"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        assert env.values() == [1.0, 2.0, 10.0]

    def test_decimals_like_one_tenth_load_as_written(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put("b.csv", ["0.1", "0.2", "123456789012.345"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        assert [repr(v) for v in env.values()] == ["1.0", "2.0", "0.1", "0.2", "123456789012.345"]

    def test_the_largest_whole_number_a_double_holds_gives_double(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [TWO_53, -TWO_53])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        assert [int(v) for v in env.values()[:2]] == [TWO_53, -TWO_53]

    def test_a_late_fraction_in_a_lone_file_gives_double(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [*range(ROWS), "2.5"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        values = env.values()
        assert values[-1] == 2.5
        assert values[:-1] == [float(i) for i in range(ROWS)]

    @pytest.mark.parametrize("late_file", ["b.csv", "0.csv"])
    def test_a_late_fraction_in_a_later_file_gives_double(
        self, tmp_path: Path, late_file: str
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put(late_file, [*range(ROWS), "2.5"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        assert sorted(env.values())[-2:] == [float(ROWS - 2), float(ROWS - 1)]
        assert 2.5 in env.values()

    def test_a_plain_sync_after_it_loads_whole_numbers_into_the_double(
        self, tmp_path: Path
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        env.put("c.csv", [7])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        assert env.values() == [1.0, 1.5, 7.0]


NOT_EXACT = [
    pytest.param([TWO_53 + 1], id="2^53+1"),
    pytest.param([-(TWO_53 + 1)], id="-(2^53+1)"),
    pytest.param(["12345678901234567891"], id="20-digit-id"),
    pytest.param(["0.00001"], id="prints-back-as-1e-05"),
    pytest.param(["007"], id="leading-zeros"),
    pytest.param(["+5"], id="plus-sign"),
    pytest.param(["1e5"], id="exponent"),
    pytest.param(["0.30000000000000004"], id="17-significant-digits"),
    pytest.param(["1234567890123.456"], id="16-significant-digits"),
    pytest.param(["N/A"], id="text"),
    pytest.param(['"1,234"'], id="thousands-separator"),
    pytest.param(["0x10"], id="hex"),
    pytest.param(["nan"], id="nan"),
    pytest.param(["inf"], id="inf"),
    pytest.param(["00.5"], id="leading-zero-decimal"),
    pytest.param([".5"], id="no-leading-digit"),
]


@pytest.mark.unit
class TestAValueADoubleWouldChangeKeepsText:
    @pytest.mark.parametrize("odd", NOT_EXACT)
    def test_the_column_is_text_exactly_as_written(self, tmp_path: Path, odd: list[Any]) -> None:
        # the odd value has a file of its own: a file holding it beside other values may be
        # typed by DuckDB's own guess (a file of 1 and nan is DOUBLE), which Dango does not change
        env = Env(tmp_path)
        env.put("a.csv", [1])
        env.put("b.csv", ["1.5"])
        env.put("c.csv", odd)
        assert env.sync()["status"] == "success"
        assert env.type_of() == "VARCHAR"
        assert env.values() == ["1", "1.5", *(str(v).strip('"') for v in odd)]

    def test_a_late_whole_number_past_two_to_the_53_keeps_text(self, tmp_path: Path) -> None:
        # the big number is a whole number in a whole-number column: only reading the whole
        # column, not DuckDB's sample, finds it
        env = Env(tmp_path)
        values: list[Any] = [*range(ROWS), TWO_53 + 1]
        env.put("a.csv", values)
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "VARCHAR"
        assert env.values() == [*(str(v) for v in values), "1.5"]

    def test_a_late_leading_zero_keeps_text(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        values: list[Any] = [*range(1, ROWS), "007"]
        env.put("a.csv", values)
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "VARCHAR"
        assert env.values()[-2:] == ["007", "1.5"]


@pytest.mark.unit
class TestDatesAndDateTimes:
    @pytest.mark.parametrize(
        ("dates", "stamps", "expected"),
        [
            pytest.param(
                ["2026-01-01"],
                ["2026-01-02 10:30:00"],
                ["2026-01-01 00:00:00", "2026-01-02 10:30:00"],
                id="space",
            ),
            pytest.param(
                ["2026-01-01"],
                ["2026-01-02T10:30:00.5"],
                ["2026-01-01 00:00:00", "2026-01-02 10:30:00.5"],
                id="T-and-fraction",
            ),
            pytest.param(
                ["2026-01-01"],
                ["2026-01-02 00:00:00"],
                ["2026-01-01 00:00:00", "2026-01-02 00:00:00"],
                id="midnight",
            ),
        ],
    )
    def test_iso_dates_and_date_times_give_timestamp(
        self, tmp_path: Path, dates: list[str], stamps: list[str], expected: list[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", dates)
        env.put("b.csv", stamps)
        assert env.sync()["status"] == "success"
        assert env.type_of() == "TIMESTAMP"
        assert [str(v) for v in env.values()] == [e.replace(".5", ".500000") for e in expected]

    def test_a_late_time_in_a_lone_date_file_gives_timestamp(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", ["2026-01-01"] * ROWS + ["2026-01-02 10:30:00"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "TIMESTAMP"
        assert [str(v) for v in env.values()[-2:]] == ["2026-01-01 00:00:00", "2026-01-02 10:30:00"]

    @pytest.mark.parametrize(
        ("dates", "stamps"),
        [
            pytest.param(["2026-01-01"], ["2026-01-02 10:30:00+02"], id="offset"),
            pytest.param(["01/02/2026"], ["31/01/2026 10:30"], id="day-month"),
            pytest.param(["2026-01-01"], ["2026-01-02 10:30"], id="no-seconds"),
        ],
    )
    def test_anything_else_keeps_text(
        self, tmp_path: Path, dates: list[str], stamps: list[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", dates)
        env.put("b.csv", stamps)
        assert env.sync()["status"] == "success"
        assert env.type_of() == "VARCHAR"
        assert env.values() == dates + stamps


@pytest.mark.unit
class TestNewColumnWithTheFlag:
    def test_a_new_column_follows_the_same_rule(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1], header="id")
        assert env.sync()["status"] == "success"
        (env.dir / "b.csv").write_text("id,amount\n2,10.5\n", encoding="utf-8")
        (env.dir / "c.csv").write_text("id,amount\n3,7\n", encoding="utf-8")
        assert env.sync(allow_schema_changes=True)["status"] == "success"
        assert env.type_of("amount") == "DOUBLE"
        assert env.query("SELECT id, amount FROM raw_x.x ORDER BY id") == [
            (1, None),
            (2, 10.5),
            (3, 7.0),
        ]


@pytest.mark.unit
class TestALaterFileIntoADoubleOrTimestampColumn:
    """A plain sync never changes a type: a later file loads when every value fits it."""

    def test_a_late_fraction_loads_into_a_double_column(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        env.put("c.csv", [*range(ROWS), "2.5"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        assert env.values()[-2:] == [float(ROWS - 1), 2.5]

    def test_a_late_time_loads_into_a_timestamp_column(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        env.put("a.csv", ["2026-01-01"])
        env.put("b.csv", ["2026-01-02 10:30:00"])
        assert env.sync()["status"] == "success"
        env.put("c.csv", ["2026-01-03"] * ROWS + ["2026-01-04 08:00:00"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "TIMESTAMP"
        assert [str(v) for v in env.values()[-2:]] == ["2026-01-03 00:00:00", "2026-01-04 08:00:00"]

    @pytest.mark.parametrize("late", ["007", str(TWO_53 + 1)])
    def test_a_late_value_a_double_would_change_is_refused(self, tmp_path: Path, late: str) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        env.put("c.csv", [*range(1, ROWS), "2.5", late])
        result = env.sync()
        assert result["status"] == "error"
        assert "type mismatch" in result["error"]
        assert env.values() == [1.0, 1.5]

    def test_a_late_fraction_into_a_whole_number_column_is_still_refused(
        self, tmp_path: Path
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        assert env.sync()["status"] == "success"
        env.put("c.csv", [*range(ROWS), "2.5"])
        assert env.sync()["status"] == "error"
        assert env.type_of() == "BIGINT"
        assert env.values() == [1, 2]


@pytest.mark.unit
class TestAFullRefreshKeepsLiveTypes:
    """A full refresh keeps a live column's type when every new value fits it unchanged."""

    def _refresh(self, env: Env, capsys: pytest.CaptureFixture[str]) -> tuple[dict[str, Any], str]:
        capsys.readouterr()
        result = env.build()
        assert result["status"] == "success", result
        return result, capsys.readouterr().out

    def test_whole_numbers_keep_a_double_column(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        (env.dir / "b.csv").unlink()
        result, shown = self._refresh(env, capsys)
        assert env.type_of(table="x_build") == "DOUBLE"
        assert env.values(table="x_build") == [1.0, 2.0]
        assert "type_changes" not in result
        assert "Column type changed" not in shown

    def test_numbers_keep_a_text_column_as_written(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put("b.csv", ["007"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "VARCHAR"
        (env.dir / "b.csv").unlink()
        env.put("c.csv", ["10.50"])
        result, shown = self._refresh(env, capsys)
        assert env.type_of(table="x_build") == "VARCHAR"
        assert env.values(table="x_build") == ["1", "2", "10.50"]
        assert "type_changes" not in result
        assert "Column type changed" not in shown
        assert "is text" not in shown  # it keeps the live type, not text for a mix of values

    def test_dates_keep_a_timestamp_column(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", ["2026-01-01"])
        env.put("b.csv", ["2026-01-02 10:30:00"])
        assert env.sync()["status"] == "success"
        (env.dir / "b.csv").unlink()
        result, _shown = self._refresh(env, capsys)
        assert env.type_of(table="x_build") == "TIMESTAMP"
        assert [str(v) for v in env.values(table="x_build")] == ["2026-01-01 00:00:00"]
        assert "type_changes" not in result

    @pytest.mark.parametrize(
        ("first", "added", "kind"),
        [
            pytest.param([1, 2], ["10.0"], "BIGINT", id="whole-decimal-into-bigint"),
            pytest.param(["2026-01-01"], ["2026-01-02 00:00:00"], "DATE", id="midnight-into-date"),
        ],
    )
    def test_a_value_that_fits_the_live_type_keeps_it(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        first: list[Any],
        added: list[Any],
        kind: str,
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", first)
        assert env.sync()["status"] == "success"
        env.put("b.csv", added)
        result, _shown = self._refresh(env, capsys)
        assert env.type_of(table="x_build") == kind
        assert "type_changes" not in result

    @pytest.mark.parametrize(
        ("first", "now", "change"),
        [
            pytest.param([1, 2], ["10.5"], "v: BIGINT -> DOUBLE", id="decimal"),
            pytest.param([1, 2], ["007"], "v: BIGINT -> VARCHAR", id="leading-zeros"),
            pytest.param(
                ["2026-01-01"],
                ["2026-01-02 10:30:00"],
                "v: DATE -> TIMESTAMP",
                id="time",
            ),
        ],
    )
    def test_a_value_that_does_not_fit_changes_the_type_and_says_so(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        first: list[Any],
        now: list[Any],
        change: str,
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", first)
        assert env.sync()["status"] == "success"
        env.put("b.csv", now)
        result, shown = self._refresh(env, capsys)
        assert result["type_changes"] == [change]
        assert shown.count("Column type changed") == 1

    def test_a_whole_number_a_double_cannot_hold_changes_a_double_column(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        (env.dir / "a.csv").unlink()
        (env.dir / "b.csv").unlink()
        env.put("c.csv", [TWO_53 + 1, 1])
        result, _shown = self._refresh(env, capsys)
        assert result["type_changes"] == ["v: DOUBLE -> BIGINT"]
        assert env.values(table="x_build") == [TWO_53 + 1, 1]
