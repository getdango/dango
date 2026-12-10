"""tests/unit/test_file_source_date_time_values.py

A CSV column DuckDB itself reads as DATE, TIMESTAMP or TIME keeps every value exactly as written.
DuckDB's own read changes some values without an error: a DATE drops whatever follows the date (an
invalid time such as ``25:00:00`` or ``23:59:60``, a time zone, any text), a TIMESTAMP moves
``24:00:00`` to the next day and drops a time zone and digits past the microsecond, a TIME drops a
time zone and trailing text. Such a column is read as text, exactly as written; a column whose
values DuckDB reads unchanged keeps its type.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion import csv_loader
from dango.ingestion.csv_late_values import changed_dates_and_times
from dango.ingestion.csv_loader import CSVLoader

pytestmark = pytest.mark.unit

ROWS = 25000  # past DuckDB's 20,480-row type sample
LATE = ROWS - 2  # the row (id) holding the odd value


class Env:
    """A loader, a data directory and a warehouse in a temp folder."""

    def __init__(self, root: Path, **config: Any) -> None:
        self.db = root / "data" / "warehouse.duckdb"
        self.db.parent.mkdir(parents=True)
        self.dir = root / "files"
        self.dir.mkdir()
        self.root = root
        self.config = CSVSourceConfig(directory=self.dir, file_pattern="*.csv", **config)

    def put(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")

    def sync(self) -> dict[str, Any]:
        return CSVLoader(self.root, self.db).load("x", self.config, "raw_x")

    def query(self, sql: str) -> list[tuple[Any, ...]]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    def type_of(self, column: str) -> str:
        return str(next(r[1] for r in self.query("DESCRIBE raw_x.x") if r[0] == column))

    def value(self, row_id: int) -> Any:
        return self.query(f"SELECT v FROM raw_x.x WHERE id = {row_id}")[0][0]


def _date(i: int) -> str:
    return (dt.date(2026, 1, 1) + dt.timedelta(days=i % 300)).isoformat()


def _stamp(i: int) -> str:
    return f"{_date(i)} 10:{i % 60:02d}:00"


def _time(i: int) -> str:
    return f"10:{i % 60:02d}:{i % 59:02d}"


def _file(normal, odd: dict[int, str], rows: int = ROWS) -> tuple[str, dict[int, str]]:
    """CSV text ``id,v`` and the value written in each row."""
    written = {i: odd.get(i, normal(i)) for i in range(rows)}
    return "id,v\n" + "".join(f"{i},{v}\n" for i, v in written.items()), written


def _assert_exact_text(env: Env, written: dict[int, str]) -> None:
    assert env.type_of("v") == "VARCHAR"
    got = dict(env.query("SELECT id, v FROM raw_x.x"))
    assert got == written


# ---- DATE: DuckDB drops what follows the date ----

INVALID_TIMES = [
    "2024-01-07 25:00:00",
    "2024-01-07 23:59:60",
    "2024-01-07T25:00:00",
    "2024-01-07 99:99:99",
    "2024-01-07 24:00:00",
]
NOT_A_TIME = ["2024-01-07 x", "2024-01-07 10:00:00+05", "2024-01-07Z", "2024-01-07 10", "epoch"]


@pytest.mark.parametrize("odd", INVALID_TIMES + NOT_A_TIME)
def test_a_date_column_with_a_late_value_that_is_not_a_plain_date_is_text(
    tmp_path: Path, odd: str
) -> None:
    env = Env(tmp_path)
    text, written = _file(_date, {LATE: odd})
    env.put("a.csv", text)

    result = env.sync()

    assert result["status"] == "success"
    _assert_exact_text(env, written)
    assert env.value(LATE) == odd


def test_a_valid_and_an_invalid_late_time_are_both_kept(tmp_path: Path) -> None:
    """A late valid time alone is read as a TIMESTAMP; next to an invalid one, both are text."""
    env = Env(tmp_path)
    text, written = _file(_date, {LATE - 5: "2024-01-07 10:30:00", LATE: "2024-01-07 25:00:00"})
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    _assert_exact_text(env, written)


def test_a_later_file_with_an_invalid_time_is_refused_by_name(tmp_path: Path) -> None:
    env = Env(tmp_path)
    env.put("a.csv", "id,v\n" + "".join(f"{i},{_date(i)}\n" for i in range(5)))
    assert env.sync()["status"] == "success"
    assert env.type_of("v") == "DATE"
    text, _written = _file(_date, {LATE: "2024-01-07 25:00:00"})
    env.put("b.csv", text)

    result = env.sync()

    assert result["status"] == "error"
    assert "b.csv" in result["error"] and "type mismatch" in result["error"]
    assert env.query("SELECT count(*) FROM raw_x.x") == [(5,)]  # nothing of b.csv loaded
    assert env.type_of("v") == "DATE"


# ---- TIMESTAMP: 24:00:00 moves to the next day, a zone and nanoseconds are dropped ----


@pytest.mark.parametrize(
    "odd",
    [
        "2024-01-07 24:00:00",
        "2024-01-07 10:00:00.1234567",
        "2024-01-07 10:00:00+05",
        "2024-01-07 10:00:00+05:30",
        "2024-01-07 10:00:00Z",
        "2024-01-07 10:00:7Z",  # a one-digit second
        "2024-01-07 1:2:3+05",
    ],
)
@pytest.mark.parametrize("rows", [12, ROWS], ids=["in-sample", "late"])
def test_a_timestamp_column_with_a_value_duckdb_changes_is_text(
    tmp_path: Path, odd: str, rows: int
) -> None:
    env = Env(tmp_path)
    text, written = _file(_stamp, {rows - 2: odd}, rows=rows)
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    if env.type_of("v") != "TIMESTAMP WITH TIME ZONE":  # DuckDB keeps the zone: no change
        _assert_exact_text(env, written)


# ---- TIME: a zone, extra digits and trailing text are dropped ----


@pytest.mark.parametrize(
    "odd",
    [
        "10:00:00 x",
        "10:00:00+05",
        "10:00:00.1234567",
        "1:2:3+05",  # one-digit fields
        "10:00:009",  # a third digit DuckDB drops
        "10:00:00:30",  # a fourth field DuckDB drops
    ],
)
def test_a_time_column_with_a_late_value_duckdb_changes_is_text(tmp_path: Path, odd: str) -> None:
    env = Env(tmp_path)
    text, written = _file(_time, {LATE: odd})
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    _assert_exact_text(env, written)


# ---- controls: these hold on the unmodified code too ----


@pytest.mark.parametrize(
    ("odd", "stored"),
    [
        ("2024-01-07", dt.date(2024, 1, 7)),
        ("2024-01-07 00:00:00", dt.date(2024, 1, 7)),  # midnight: the date is the whole value
        ("2024-1-7", dt.date(2024, 1, 7)),  # written without zeros, the same date
    ],
)
def test_a_date_column_whose_values_duckdb_reads_unchanged_stays_a_date(
    tmp_path: Path, odd: str, stored: dt.date
) -> None:
    env = Env(tmp_path)
    text, _written = _file(_date, {LATE: odd})
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    assert env.type_of("v") == "DATE"
    assert env.value(LATE) == stored
    assert env.value(5) == dt.date.fromisoformat(_date(5))


def test_a_day_month_year_date_column_stays_a_date(tmp_path: Path) -> None:
    env = Env(tmp_path)
    text, _written = _file(lambda i: dt.date.fromisoformat(_date(i)).strftime("%d/%m/%Y"), {})
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    assert env.type_of("v") == "DATE"
    assert env.value(5) == dt.date.fromisoformat(_date(5))


def test_a_timestamp_column_written_with_t_and_trailing_zeros_stays_a_timestamp(
    tmp_path: Path,
) -> None:
    env = Env(tmp_path)
    text, _written = _file(_stamp, {LATE: "2024-01-07T10:00:00.500", 7: "2024-01-07 10:00"})
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    assert env.type_of("v") == "TIMESTAMP"
    assert env.value(LATE) == dt.datetime(2024, 1, 7, 10, 0, 0, 500000)
    assert env.value(7) == dt.datetime(2024, 1, 7, 10, 0)


def test_a_time_column_of_plain_times_stays_a_time(tmp_path: Path) -> None:
    env = Env(tmp_path)
    text, _written = _file(_time, {LATE: "24:00:00"})
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    assert env.type_of("v") == "TIME"
    assert env.value(5) == dt.time(10, 5, 5)


def test_an_impossible_date_is_text_as_before(tmp_path: Path) -> None:
    env = Env(tmp_path)
    text, written = _file(_date, {LATE: "2024-02-30"})
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    _assert_exact_text(env, written)


def test_a_declared_date_format_is_handled_as_before(tmp_path: Path) -> None:
    """A declared format reads the column itself: a value that is not a date keeps it text."""
    env = Env(tmp_path, date_format="%d/%m/%Y")
    text, written = _file(
        lambda i: dt.date.fromisoformat(_date(i)).strftime("%d/%m/%Y"),
        {LATE: "07/01/2024 25:00:00"},
    )
    env.put("a.csv", text)

    assert env.sync()["status"] == "success"
    _assert_exact_text(env, written)


@pytest.mark.parametrize("declared", [True, False])
def test_a_declared_timestamp_format_keeps_its_type_and_its_one_read(
    tmp_path: Path, declared: bool
) -> None:
    """A declared format reads the values itself (``PM`` included); no extra check reads a file
    with no other date or time column."""
    env = Env(tmp_path, **({"timestamp_format": "%Y-%m-%d %I:%M:%S %p"} if declared else {}))
    text, _written = _file(lambda i: f"{_date(i)} 01:{i % 60:02d}:00 PM", {})
    env.put("a.csv", text)
    real = csv_loader.changed_dates_and_times
    with patch.object(csv_loader, "changed_dates_and_times", wraps=real) as check:
        assert env.sync()["status"] == "success"

    if declared:
        check.assert_not_called()
        assert env.type_of("v") == "TIMESTAMP"
        assert env.value(5) == dt.datetime.fromisoformat(f"{_date(5)} 13:05:00")
    else:  # DuckDB does not read this as a TIMESTAMP itself: text, no date column to check
        check.assert_not_called()
        assert env.type_of("v") == "VARCHAR"


@pytest.mark.parametrize("kind", ["DATE", "TIMESTAMP", "TIME"])
def test_a_value_duckdb_cannot_read_at_all_is_left_to_the_existing_checks(kind: str) -> None:
    """Only a value DuckDB's own read stores (changed) is reported here; one it cannot read
    makes that read fail, which ``csv_text_columns`` already handles."""
    con = duckdb.connect()
    con.execute("CREATE TABLE t (v VARCHAR)")
    con.execute("INSERT INTO t VALUES ('n/a'), ('2024-02-30 x'), ('25:61:00 x')")

    assert changed_dates_and_times(con, "t", {"v": kind}) == set()
    changed = "10:00:00+05" if kind == "TIME" else "2024-01-07 10:00:00+05"  # the zone is dropped
    con.execute("INSERT INTO t VALUES (?)", [changed])
    assert changed_dates_and_times(con, "t", {"v": kind}) == {"v"}


def test_a_check_that_cannot_read_the_file_keeps_the_columns_already_found(
    tmp_path: Path,
) -> None:
    """The extra read failing (a file changed or locked in between) loses nothing found before:
    a late valid time in a date column is still kept (read as a TIMESTAMP, as before). A second,
    plain date column is what the check reads."""
    env = Env(tmp_path)
    text, _written = _file(_date, {LATE: "2024-01-07 10:30:00"})
    lines = text.splitlines()
    plain = [lines[0] + ",w"] + [f"{line},{_date(i)}" for i, line in enumerate(lines[1:])]
    env.put("a.csv", "\n".join(plain) + "\n")

    failing = patch.object(
        csv_loader, "changed_dates_and_times", side_effect=duckdb.IOException("gone")
    )
    with failing as check:
        assert env.sync()["status"] == "success"
    assert check.call_count == 1
    assert env.value(LATE) == dt.datetime(2024, 1, 7, 10, 30)
    assert env.type_of("w") == "DATE"


# ---- a declared format covers its own columns only: the other date/time columns are checked ----

DECLARED_CASES = [
    # (declared, declared column (name, type, value), checked column (name, value), odd value)
    (
        {"date_format": "%d/%m/%Y"},
        ("d", "DATE", "07/01/2024"),
        ("ts", "2024-01-07 10:00:00"),
        "2024-01-07 24:00:00",
    ),
    (
        {"date_format": "%d/%m/%Y"},
        ("d", "DATE", "07/01/2024"),
        ("ts", "2024-01-07 10:00:00"),
        "2024-01-07 10:00:00.1234567",
    ),
    ({"date_format": "%d/%m/%Y"}, ("d", "DATE", "07/01/2024"), ("t", "10:00:00"), "10:00:00+05"),
    (
        {"timestamp_format": "%d/%m/%Y %H:%M"},
        ("ts", "TIMESTAMP", "07/01/2024 10:00"),
        ("d", "2024-01-07"),
        "2024-01-07 25:00:00",
    ),
    # a second column of the declared kind that the format does not convert (ISO values under a
    # local-layout format, or a value the format cannot read) is read by DuckDB's own parser
    (
        {"timestamp_format": "%d/%m/%Y %H:%M"},
        ("ts", "TIMESTAMP", "07/01/2024 10:00"),
        ("z", "2024-01-07 10:00:00"),
        "2024-01-07 24:00:00",
    ),
    (
        {"timestamp_format": "%d/%m/%Y %H:%M"},
        ("ts", "TIMESTAMP", "07/01/2024 10:00"),
        ("z", "2024-01-07 10:00:00"),
        "2024-01-07 10:00:00.1234567",
    ),
    ({"date_format": "%Y-%m-%d"}, ("d", "DATE", "2024-01-07"), ("e", "2024-01-08"), "epoch"),
]


@pytest.mark.parametrize("rows", [12, ROWS], ids=["in-sample", "late"])
@pytest.mark.parametrize(
    ("declared", "own", "other", "odd"),
    DECLARED_CASES,
    ids=[
        "ts-24h",
        "ts-7-digits",
        "time-zone",
        "date-invalid-time",
        "same-kind-ts-24h",
        "same-kind-ts-7-digits",
        "same-kind-date-epoch",
    ],
)
def test_a_declared_format_still_checks_the_other_date_and_time_columns(
    tmp_path: Path, declared: dict, own: tuple, other: tuple, odd: str, rows: int
) -> None:
    env = Env(tmp_path, **declared)
    own_name, own_type, own_value = own
    other_name, other_value = other
    written = {i: (odd if i == rows - 2 else other_value) for i in range(rows)}
    body = "".join(f"{i},{own_value},{v}\n" for i, v in written.items())
    env.put("a.csv", f"id,{own_name},{other_name}\n{body}")

    assert env.sync()["status"] == "success"

    assert env.type_of(own_name) == own_type  # the declared format still reads its column
    assert env.type_of(other_name) == "VARCHAR"
    got = dict(env.query(f"SELECT id, {other_name} FROM raw_x.x"))
    assert got == written
