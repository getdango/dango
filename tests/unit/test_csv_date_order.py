"""tests/unit/test_csv_date_order.py

CSV dates that could be day-first or month-first are read the same way across a source's files.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import duckdb
import pytest
from rich.console import Console

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader


class _Source:
    """A file source with a real warehouse, and the loader's console output."""

    def __init__(self, root: Path) -> None:
        self.data = root / "files"
        self.data.mkdir()
        self.db = root / "w.duckdb"
        self.loader = CSVLoader(root, self.db)
        self.config = CSVSourceConfig(directory=self.data, file_pattern="*.csv")
        self.output = ""

    def write(self, name: str, *rows: str, header: str = "id,d") -> Path:
        path = self.data / name
        path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
        return path

    def load(self, **kwargs: Any) -> dict[str, Any]:
        console = Console(width=2000, record=True)
        with patch("dango.ingestion.csv_loader.console", console):
            result = self.loader.load("sales", self.config, "raw_sales", **kwargs)
        self.output = console.export_text()
        return result

    def query(self, sql: str) -> list[tuple]:
        conn = duckdb.connect(str(self.db))
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def dates(self, column: str = "d") -> dict[int, Any]:
        return dict(self.query(f"SELECT id, {column} FROM raw_sales.sales"))


@pytest.fixture()
def source(tmp_path: Path) -> _Source:
    return _Source(tmp_path)


@pytest.mark.unit
class TestOneOrderPerSource:
    def test_ambiguous_file_follows_a_month_first_file(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")

        assert source.load()["status"] == "success"

        assert source.dates() == {1: date(2026, 5, 6), 2: date(2026, 6, 25)}
        assert "a.csv" in source.output and "month first" in source.output

    def test_column_types_are_unchanged(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026,2026-06-05", header="id,d,iso")
        source.write("b.csv", "2,06/25/2026,2026-06-25", header="id,d,iso")
        source.load()

        types = {r[0]: r[1] for r in source.query("DESCRIBE raw_sales.sales")}
        assert (types["d"], types["iso"]) == ("DATE", "TIMESTAMP")
        assert source.dates() == {1: date(2026, 5, 6), 2: date(2026, 6, 25)}
        assert source.dates("iso")[1] == datetime(2026, 6, 5)

    def test_ambiguous_files_stay_day_first_beside_a_day_first_file(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,25/06/2026")
        source.load()

        assert source.dates() == {1: date(2026, 6, 5), 2: date(2026, 6, 25)}
        assert "either way" not in source.output

    def test_only_ambiguous_files_are_read_as_before(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,07/08/2026")
        source.load()

        assert source.dates() == {1: date(2026, 6, 5), 2: date(2026, 8, 7)}
        assert "either way" not in source.output

    def test_later_ambiguous_file_follows_an_already_loaded_one(self, source: _Source) -> None:
        source.write("b.csv", "2,06/25/2026")
        source.load()
        source.write("a.csv", "1,05/06/2026")
        source.load()

        assert source.dates() == {1: date(2026, 5, 6), 2: date(2026, 6, 25)}

    def test_updated_ambiguous_file_follows_the_source(self, source: _Source) -> None:
        source.write("a.csv", "1,05/20/2026")
        source.write("b.csv", "2,06/25/2026")
        source.load()
        source.write("a.csv", "1,05/06/2026", "3,07/08/2026")
        assert source.load()["updated"] == 1

        assert source.dates() == {
            1: date(2026, 5, 6),
            2: date(2026, 6, 25),
            3: date(2026, 7, 8),
        }

    def test_date_and_time_columns_are_left_as_before(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026 10:11:12")
        source.write("b.csv", "2,25/06/2026 10:11:12")
        source.load()

        assert source.dates()[1] == datetime(2026, 6, 5, 10, 11, 12)

    def test_a_file_with_day_first_times_keeps_its_dates_day_first_too(
        self, source: _Source
    ) -> None:
        """Dates and times of one row must not end up in different orders."""
        header = "id,d,ts"
        source.write("a.csv", "1,05/06/2026,05/06/2026 10:00:00", header=header)
        source.write("b.csv", "2,06/25/2026,2026-06-25 10:00:00", header=header)
        source.load()

        assert source.dates()[1] == date(2026, 6, 5)
        assert source.dates("ts")[1] == datetime(2026, 6, 5, 10, 0, 0)
        assert "also has date-and-time values" in source.output

    def test_month_first_times_in_the_file_do_not_stop_the_dates(self, source: _Source) -> None:
        """DuckDB reads an ambiguous 12-hour time month first already."""
        header = "id,d,ts"
        source.write("a.csv", "1,05/06/2026,05/06/2026 10:00:00 PM", header=header)
        source.write("b.csv", "2,06/25/2026,06/25/2026 10:00:00 PM", header=header)
        source.load()

        assert source.dates()[1] == date(2026, 5, 6)
        assert source.dates("ts")[1] == datetime(2026, 5, 6, 22, 0, 0)

    def test_only_recently_modified_unchanged_files_are_looked_at(self, source: _Source) -> None:
        old_proof = source.write("old.csv", "1,06/25/2026")
        newer = source.write("newer.csv", "2,2026-06-02")
        os.utime(old_proof, (1_700_000_000, 1_700_000_000))
        os.utime(newer, (1_750_000_000, 1_750_000_000))
        source.load()
        source.write("a.csv", "3,05/06/2026")
        with patch("dango.ingestion.csv_date_order._MAX_UNCHANGED_LOOKED_AT", 1):
            source.load()
        assert source.dates()[3] == date(2026, 6, 5)

        os.utime(old_proof, (1_760_000_000, 1_760_000_000))  # now reloaded: always looked at
        source.write("c.csv", "4,05/06/2026")
        source.load()
        assert source.dates()[4] == date(2026, 5, 6)

    def test_another_date_layout_is_not_evidence(self, source: _Source) -> None:
        source.write("a.csv", "1,05.06.2026")
        source.write("b.csv", "2,06/25/2026")
        source.load()

        assert source.dates()[1] == date(2026, 6, 5)

    def test_both_orders_in_one_source_are_left_alone_and_reported(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")
        source.write("c.csv", "3,25/06/2026")
        source.load()

        assert source.dates() == {
            1: date(2026, 6, 5),
            2: date(2026, 6, 25),
            3: date(2026, 6, 25),
        }
        assert "both orders" in source.output

    def test_rows_loaded_earlier_stay_and_a_full_refresh_is_suggested(
        self, source: _Source
    ) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.load()
        source.write("b.csv", "2,06/25/2026")
        source.load()

        assert source.dates()[1] == date(2026, 6, 5)  # not re-read, not changed
        assert "a.csv" in source.output and "--full-refresh" in source.output

        source.write("c.csv", "3,06/26/2026")
        source.load()
        assert "--full-refresh" not in source.output  # said once, when it became known

    def test_a_file_that_fits_one_order_only_in_its_first_rows_is_not_overridden(
        self, source: _Source
    ) -> None:
        """A day above 12 far down the file: the sample alone would call it ambiguous."""
        rows = [f"{i},05/06/2026" for i in range(30000)]
        source.write("a.csv", *rows, "99999,25/06/2026")
        source.write("b.csv", "100000,06/25/2026")
        source.load()

        # a.csv can only be read day first, so it is not switched
        assert "could be read either way: read" not in source.output
        assert source.query("SELECT d FROM raw_sales.sales WHERE id = 99999") == [
            (date(2026, 6, 25),)
        ]

    def test_a_failure_while_looking_leaves_the_file_read_as_before(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")
        with patch(
            "dango.ingestion.csv_date_order.DateOrder._sniff",
            side_effect=RuntimeError("boom"),
        ):
            assert source.load()["status"] == "success"

        assert source.dates()[1] == date(2026, 6, 5)

    def test_an_interrupt_while_looking_stops_the_load(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026")
        with (
            patch(
                "dango.ingestion.csv_date_order.DateOrder._sniff",
                side_effect=duckdb.InterruptException("stop"),
            ),
            pytest.raises((KeyboardInterrupt, duckdb.InterruptException)),
        ):
            source.load()

    def test_a_quote_and_brackets_in_the_file_name_are_handled(self, source: _Source) -> None:
        source.write("o'brien [red].csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")
        source.load()

        assert source.dates() == {1: date(2026, 5, 6), 2: date(2026, 6, 25)}
        assert "o'brien [red].csv" in source.output

    def test_many_switched_files_are_reported_in_one_line(self, source: _Source) -> None:
        for number in range(1, 6):
            source.write(f"a{number}.csv", f"{number},05/06/2026")
        source.write("b.csv", "9,06/25/2026")
        source.load()

        assert source.output.count("could be read either way") == 1
        assert "a1.csv, a2.csv, a3.csv and 2 more" in source.output
