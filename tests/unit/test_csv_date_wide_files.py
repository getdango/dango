"""tests/unit/test_csv_date_wide_files.py

Files with many date columns: the checks ask a few columns at a time (hundreds of regular
expressions in one query used gigabytes), and the answers still land on the right column.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import duckdb
import pytest

from dango.ingestion.csv_dates import DateSettings, scan_file
from tests.factories.csv_dates import DateSource

pytestmark = pytest.mark.unit

BATCH = 25
COLUMNS = 60


class _Spy:
    """A connection that records the statements it is asked to run."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn, self.sql = conn, []

    def execute(self, sql: str, *args):
        self.sql.append(sql)
        return self.conn.execute(sql, *args)


def _wide(root: Path, value: str, *, rows: int = 3) -> tuple[Path, list[str]]:
    """A file of ``COLUMNS`` date columns ``c00``..; every cell is *value* (and an id)."""
    source = DateSource(root)
    names = [f"c{i:02}" for i in range(COLUMNS)]
    lines = [",".join([str(r), *[value] * COLUMNS]) for r in range(1, rows + 1)]
    return source.write("a.csv", *lines, header=",".join(["id", *names])), names


def _named_in(sql: str, names: list[str]) -> int:
    return len({n for n in names if re.search(rf'"{n}"', sql)})


class TestQueriesStayNarrow:
    @pytest.mark.parametrize("settings", [DateSettings(), DateSettings("%d/%m/%Y")])
    def test_no_query_names_more_than_a_batch_of_date_columns(
        self, tmp_path: Path, settings: DateSettings
    ) -> None:
        path, names = _wide(tmp_path, "03/04/2026", rows=20001)
        spy = _Spy(duckdb.connect())

        scan_file(
            spy, str(path), settings, full=settings.declared, only_numeric=not settings.declared
        )

        assert spy.sql
        assert max(_named_in(sql, names) for sql in spy.sql) <= BATCH

    def test_the_first_bad_rows_are_asked_a_batch_at_a_time_too(self, tmp_path: Path) -> None:
        path, names = _wide(tmp_path, "05/06/26")
        spy = _Spy(duckdb.connect())

        scans = scan_file(spy, str(path), DateSettings("%d/%m/%Y"), full=True)

        assert [s.first_bad_row for s in scans[1:]] == [1] * COLUMNS
        assert max(_named_in(sql, names) for sql in spy.sql) <= BATCH


class TestColumnsPastTheBatchAreStillRight:
    @pytest.mark.parametrize("position", [31, 55])
    def test_a_declared_order_applies_to_a_date_column_far_to_the_right(
        self, tmp_path: Path, position: int
    ) -> None:
        source = DateSource(tmp_path, date_format="%m/%d/%Y")
        names = [f"t{i:02}" for i in range(COLUMNS)]
        names[position] = "d"
        cells = ["x"] * COLUMNS
        cells[position] = "03/04/2026"
        source.write("a.csv", ",".join(["1", *cells]), header=",".join(["id", *names]))

        assert source.load()["status"] == "success"
        assert source.type_of() == "DATE"
        assert source.values() == {1: date(2026, 3, 4)}

    def test_a_warning_names_a_column_far_to_the_right(self, tmp_path: Path) -> None:
        source = DateSource(tmp_path)
        names = [f"t{i:02}" for i in range(COLUMNS)]
        names[40] = "when"
        cells = ["x"] * COLUMNS
        cells[40] = "03/04/2026"
        source.write("a.csv", ",".join(["1", *cells]), header=",".join(["id", *names]))
        warnings = source.load()["date_warnings"]

        assert len(warnings) == 1 and "'when'" in warnings[0]


class TestLateTextBesideAConvertedColumn:
    def test_a_text_column_is_read_as_text_while_another_column_is_converted(
        self, tmp_path: Path
    ) -> None:
        source = DateSource(tmp_path, date_format="%d/%m/%Y")
        rows = [f"{i},03/04/2026,05/06/2026" for i in range(1, 60001)]
        rows[49999] = "50000,03/04/2026,n/a"
        source.write("a.csv", *rows, header="id,d,e")
        result = source.load()

        assert result["status"] == "success"
        assert source.type_of("d") == "DATE"
        assert source.type_of("e") == "VARCHAR"
        assert source.values("e")[50000] == "n/a"
        assert source.values("d")[1] == date(2026, 4, 3)
