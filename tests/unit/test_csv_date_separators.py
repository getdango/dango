"""tests/unit/test_csv_date_separators.py

Dates written with dots (03.04.2026) are read like those written with slashes: checked when a
format is declared, and reported when none is. Values that only look a little like dates are not.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from tests.factories.csv_dates import DateSource

pytestmark = pytest.mark.unit


class TestDottedDates:
    def test_two_files_in_two_orders_are_reported_without_a_setting(self, tmp_path: Path) -> None:
        source = DateSource(tmp_path)
        source.write("a.csv", "1,03.04.2026")
        source.write("b.csv", "2,04.13.2026")
        warnings = source.load()["date_warnings"]

        assert warnings and "'d'" in warnings[0] and "03.04.2026" not in "".join(warnings)

    def test_an_ambiguous_dotted_column_is_reported(self, tmp_path: Path) -> None:
        source = DateSource(tmp_path)
        source.write("a.csv", "1,03.04.2026", "2,05.06.2026")
        warnings = source.load()["date_warnings"]

        assert len(warnings) == 1 and "date_format" in warnings[0] and "%d.%m.%Y" in warnings[0]

    def test_a_dotted_column_fails_a_slash_format_instead_of_being_read_some_other_way(
        self, tmp_path: Path
    ) -> None:
        source = DateSource(tmp_path, date_format="%m/%d/%Y")
        source.write("a.csv", "1,03.04.2026")
        result = source.load()

        assert result["status"] == "error"
        assert "date_format" in result["failed_files"][0]["reason"]
        assert "03.04.2026" not in result["failed_files"][0]["reason"]

    def test_a_dotted_format_still_reads_a_dotted_column(self, tmp_path: Path) -> None:
        source = DateSource(tmp_path, date_format="%d.%m.%Y")
        source.write("a.csv", "1,03.04.2026")

        assert source.load()["status"] == "success"
        assert source.values() == {1: date(2026, 4, 3)}


class TestWhatIsNotADate:
    @pytest.mark.parametrize(
        "values",
        [
            ["2026-04-03", "2026-05-06"],
            ["2026-04-03 10:11:12", "2026-05-06 01:02:03"],
            ["1.5", "3.14"],
            ["1.2.3", "10.4.2"],
            ["10.4.12", "11.5.13"],
            ["2026.4.3", "2026.5.6"],
            ["3.141.5926", "10.20.30"],
        ],
    )
    def test_nothing_is_reported_or_refused(self, tmp_path: Path, values: list[str]) -> None:
        for settings in ({}, {"date_format": "%d/%m/%Y"}):
            source = DateSource(tmp_path / ("s" if settings else "n"), **settings)
            source.write("a.csv", *[f"{i},{v}" for i, v in enumerate(values, 1)])
            result = source.load()

            assert result["status"] == "success"
            assert result["date_warnings"] == []
