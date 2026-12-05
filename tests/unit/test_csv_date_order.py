"""tests/unit/test_csv_date_order.py

CSV dates that could be day-first or month-first are read the same way across a source's files.
"""

from __future__ import annotations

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

    def test_timestamps_follow_the_source(self, source: _Source) -> None:
        source.write("a.csv", "1,05/06/2026 10:11:12")
        source.write("b.csv", "2,06/25/2026 10:11:12")
        source.load()

        assert source.dates()[1] == datetime(2026, 5, 6, 10, 11, 12)

    def test_am_pm_times_follow_a_day_first_file(self, source: _Source) -> None:
        """DuckDB reads an ambiguous 12-hour time month first; the source can say otherwise."""
        source.write("a.csv", "1,05/06/2026 10:11:12 PM")
        source.write("b.csv", "2,25/06/2026 10:11:12 PM")
        source.load()

        assert source.dates()[1] == datetime(2026, 6, 5, 22, 11, 12)

    def test_two_files_that_can_both_be_read_either_way_prove_nothing(
        self, source: _Source
    ) -> None:
        # DuckDB picks month first for the first and day first for the second
        source.write("a.csv", "1,05/06/2026 10:11:12 PM,05/06/2026", header="id,d,e")
        source.write("b.csv", "2,07/08/2026 10:11:12 PM,07/08/2026", header="id,d,e")
        source.write("c.csv", "3,09/10/2026 22:11:12,09/10/2026", header="id,d,e")
        source.load(allow_schema_changes=True)

        assert source.dates()[1] == datetime(2026, 5, 6, 22, 11, 12)
        assert source.dates("e")[1] == date(2026, 6, 5)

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

        assert "month first" not in source.output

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

    def test_a_quote_in_the_file_name_is_handled(self, source: _Source) -> None:
        source.write("o'brien [red].csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")
        source.load()

        assert source.dates()[2] == date(2026, 6, 25)
