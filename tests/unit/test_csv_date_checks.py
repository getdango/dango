"""tests/unit/test_csv_date_checks.py

How the date checks behave: four-digit years, what a check costs, the warning lines and what the
history records.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import duckdb
import pytest

from dango.config.models import DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.csv_date_warnings import disagreement_warnings
from dango.ingestion.csv_dates import DateSettings, scan_file
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.utils.sync_history import load_sync_history
from tests.factories.csv_dates import NAME, DateSource

pytestmark = pytest.mark.unit


@pytest.fixture()
def source(tmp_path: Path) -> DateSource:
    return DateSource(tmp_path)


def _declared(tmp_path: Path, **settings: str) -> DateSource:
    return DateSource(tmp_path, **settings)


class TestFourDigitYearsAreFourDigits:
    """DuckDB's %Y also takes 05/06/26 as the year 26; a declared %Y must not."""

    def test_a_two_digit_year_fails_a_four_digit_format(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("jan.csv", "1,03/04/2026")
        source.write("feb.csv", "2,05/06/26")
        result = source.load()

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["feb.csv"]
        assert source.values() == {1: date(2026, 4, 3)}
        reason = result["failed_files"][0]["reason"]
        assert "'d'" in reason and "%d/%m/%Y" in reason
        assert "05/06/26" not in reason + result["error"] + source.output

    def test_a_two_digit_year_among_four_digit_ones_in_one_file_fails_the_file(
        self, tmp_path: Path
    ) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026", "2,05/06/26")
        result = source.load()

        assert result["status"] == "error"
        assert "row 2" in result["failed_files"][0]["reason"]

    def test_a_two_digit_year_fails_a_four_digit_timestamp_format(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, timestamp_format="%d/%m/%Y %H:%M:%S")
        source.write("a.csv", "1,05/06/26 10:11:12")
        result = source.load()

        assert result["status"] == "error"
        assert "timestamp_format" in result["failed_files"][0]["reason"]

    def test_a_four_digit_year_still_fails_a_two_digit_format(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%y")
        source.write("a.csv", "1,05/06/2026")

        assert source.load()["status"] == "error"


class _Spy:
    """A connection that records the statements it is asked to run."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn, self.sql = conn, []

    def execute(self, sql: str, *args):
        self.sql.append(sql)
        return self.conn.execute(sql, *args)


class TestCheckingCost:
    def test_a_clean_file_is_checked_with_aggregates_only(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        path = source.write("a.csv", "1,03/04/2026", "2,05/06/2026")
        spy = _Spy(duckdb.connect())

        scans = scan_file(spy, str(path), DateSettings("%d/%m/%Y"), full=True)

        assert [s.bad_count for s in scans] == [0, 0]
        text = " ".join(spy.sql).lower()
        assert "row_number" not in text
        assert "parallel" not in text

    def test_the_first_bad_row_is_still_found(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        path = source.write("a.csv", "1,03/04/2026", "2,13/25/2026", "3,13/26/2026")

        scans = scan_file(duckdb.connect(), str(path), DateSettings("%d/%m/%Y"), full=True)

        assert (scans[1].bad_count, scans[1].first_bad_row) == (2, 2)


class TestEmptyListWhenClean:
    """A sync that looked at CSV files records its warnings, an empty list when there are none."""

    def test_a_clean_load_records_an_empty_list(self, source: DateSource) -> None:
        source.write("a.csv", "1,2026-06-05")

        assert source.load()["date_warnings"] == []

    def test_a_declared_clean_load_records_an_empty_list(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026")

        assert source.load()["date_warnings"] == []

    def test_a_sync_that_loads_no_csv_file_records_nothing(self, source: DateSource) -> None:
        source.write("a.csv", "1,03/04/2026")
        source.load()

        assert "date_warnings" not in source.load()

    def test_the_history_entry_of_a_later_clean_sync_has_the_empty_list(
        self, tmp_path: Path
    ) -> None:
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        (uploads / "a.csv").write_text("id,d\n1,03/04/2026\n", encoding="utf-8")
        files = LocalFilesSourceConfig(directory=uploads, file_pattern="*.csv")
        data_source = DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=files)
        runner = DltPipelineRunner(tmp_path)
        runner.run_source(data_source)
        (uploads / "b.csv").write_text("id,d\n2,2026-06-05\n", encoding="utf-8")

        runner.run_source(data_source)

        newest, older = load_sync_history(tmp_path, NAME, limit=2)
        assert newest["date_warnings"] == []
        assert older["date_warnings"]


def _one_ambiguous_column_per_file(source: DateSource, files: int) -> None:
    """File *i* has an ambiguous date in column ``d<i>`` only: every column is its own warning."""
    header = ",".join(["id", *[f"d{i}" for i in range(files)]])
    for i in range(files):
        cells = ["03/04/2026" if j == i else "13/04/2026" for j in range(files)]
        source.write(f"f{i:02}.csv", ",".join([str(i), *cells]), header=header)


class TestWarningLines:
    def test_there_are_at_most_ten_lines_and_the_summary_is_one_of_them(
        self, source: DateSource
    ) -> None:
        _one_ambiguous_column_per_file(source, 12)
        result = source.load()

        warnings = result["date_warnings"]
        assert len(warnings) == 10
        assert "and 3 more" in warnings[-1]
        assert sum(1 for line in source.output.splitlines() if "date_format" in line) <= 10

    def test_exactly_ten_warnings_need_no_summary(self, source: DateSource) -> None:
        _one_ambiguous_column_per_file(source, 10)
        result = source.load()

        assert len(result["date_warnings"]) == 10
        assert not any("more" in w for w in result["date_warnings"])

    def test_columns_of_one_file_with_one_layout_share_a_line(self, source: DateSource) -> None:
        names = [f"c{i}" for i in range(15)]
        row = ",".join(["1", *["03/04/2026"] * 15])
        for i in range(3):
            source.write(f"f{i}.csv", row, header=",".join(["id", *names]))
        result = source.load()

        assert len(result["date_warnings"]) == 1
        text = result["date_warnings"][0]
        assert "c0" in text and "12 more" in text
        assert len(text) < 400

    def test_the_advice_is_short(self, source: DateSource) -> None:
        source.write("a.csv", "1,03/04/2026")
        text = source.load()["date_warnings"][0]

        assert len(text) < 330
        assert "date_format" in text and "--full-refresh" in text


class TestTimestampWording:
    def test_times_without_seconds_are_text_and_the_warning_says_so(
        self, source: DateSource
    ) -> None:
        source.write("a.csv", "1,03/04/2026 10:11")
        result = source.load()

        assert source.type_of() == "VARCHAR"
        text = result["date_warnings"][0]
        assert "text" in text and "guess" not in text
        assert "timestamp_format" in text

    def test_times_with_seconds_are_guessed_per_file(self, source: DateSource) -> None:
        source.write("a.csv", "1,03/04/2026 10:11:12")
        text = source.load()["date_warnings"][0]

        assert "guess" in text and "text" not in text

    def test_fractional_seconds_cannot_be_declared_and_the_file_says_why(
        self, tmp_path: Path
    ) -> None:
        source = _declared(tmp_path, timestamp_format="%d/%m/%Y %H:%M:%S")
        source.write("a.csv", "1,03/04/2026 10:11:12.123")
        result = source.load()

        assert result["status"] == "error"
        assert "timestamp_format" in result["failed_files"][0]["reason"]


class TestNoSettingMeansNoNewFailures:
    def test_an_unreadable_file_still_fails_the_whole_load_as_before(
        self, source: DateSource
    ) -> None:
        source.write("a.csv", "1,03/04/2026")
        (source.data / "b.csv").write_bytes(b"id,d\n2,caf\xe9\n")
        source.write("c.csv", "3,05/06/2026")
        result = source.load()

        assert result["status"] == "error"
        assert result["new"] == 0
        assert "failed_files" not in result or not result["failed_files"]


class TestDisagreementNeedsALoadingFile:
    def test_earlier_files_that_disagree_among_themselves_are_not_reported(
        self, source: DateSource
    ) -> None:
        day_first = source.write("a.csv", "1,25/01/2026", "2,03/04/2026")
        month_first = source.write("b.csv", "3,01/25/2026", "4,03/04/2026")
        other = source.write("c.csv", "5,05/06/26")
        conn = duckdb.connect()

        reported = disagreement_warnings(
            conn, NAME, [str(other)], [str(day_first), str(month_first)]
        )

        assert reported == []

    def test_a_loading_file_that_disagrees_with_an_earlier_one_is_reported(
        self, source: DateSource
    ) -> None:
        day_first = source.write("a.csv", "1,25/01/2026", "2,03/04/2026")
        month_first = source.write("b.csv", "3,01/25/2026", "4,03/04/2026")
        conn = duckdb.connect()

        reported = disagreement_warnings(conn, NAME, [str(month_first)], [str(day_first)])

        assert len(reported) == 1 and "disagree" in reported[0]


class TestRemovedFileWhileSyncing:
    def test_an_unchanged_file_that_vanishes_does_not_break_the_load(
        self, source: DateSource
    ) -> None:
        new = source.write("a.csv", "1,03/04/2026")
        gone = str(source.data / "gone.csv")  # no such file any more
        classified = {
            "new": [(str(new), {"size": 1, "mtime": datetime(2026, 1, 1)})],
            "updated": [],
            "unchanged": [(gone, {"size": 1, "mtime": datetime(2026, 1, 2)})],
            "deleted": [],
        }
        conn = duckdb.connect()

        source.loader._prepare_dates(conn, NAME, source.config, classified)

        assert source.loader.date_warnings


class TestWhichColumnsAreChecked:
    def test_only_columns_that_look_like_dates_get_the_full_check(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        path = source.write(
            "a.csv", "1,03/04/2026,hello,5", "2,05/06/2026,world,6", header="id,d,note,n"
        )
        spy = _Spy(duckdb.connect())

        scan_file(spy, str(path), DateSettings("%d/%m/%Y"), full=True)

        detail = [sql for sql in spy.sql if "bool_or" in sql]
        assert detail
        for sql in detail:
            assert '"d"' in sql
            assert not any(f'"{name}"' in sql for name in ("id", "note", "n"))

    @pytest.mark.parametrize(
        ("setting", "text", "expected"),
        [
            ("%d %b %Y", "05 Jun 2026", date(2026, 6, 5)),
            ("%B %d, %Y", "June 05, 2026", date(2026, 6, 5)),
        ],
    )
    def test_month_names_load_as_dates(
        self, tmp_path: Path, setting: str, text: str, expected: date
    ) -> None:
        source = _declared(tmp_path, date_format=setting)
        source.write("a.csv", f'1,"{text}"')
        result = source.load()

        assert result["status"] == "success"
        assert source.type_of() == "DATE"
        assert source.values() == {1: expected}

    def test_a_date_column_empty_in_the_sample_is_still_read_with_the_format(
        self, tmp_path: Path
    ) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        rows = [f"{i}," for i in range(1, 30001)] + [f"{i},03/04/2026" for i in range(30001, 30011)]
        source.write("a.csv", *rows)
        result = source.load()

        assert result["status"] == "success"
        assert source.type_of() == "DATE"
        assert source.values()[30001] == date(2026, 4, 3)
        assert source.values()[1] is None

    def test_a_bad_value_in_a_column_empty_in_the_sample_fails_the_file(
        self, tmp_path: Path
    ) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        rows = [f"{i}," for i in range(1, 30001)] + ["30001,05/06/26"]
        source.write("a.csv", *rows)
        result = source.load()

        assert result["status"] == "error"
        assert "row 30001" in result["failed_files"][0]["reason"]
        assert "05/06/26" not in result["error"] + source.output

    def test_text_after_the_sample_leaves_the_column_as_text_and_the_sync_loads(
        self, tmp_path: Path
    ) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        rows = [f"{i},03/04/2026" for i in range(1, 60001)]
        rows[49999] = "50000,n/a"
        source.write("a.csv", *rows)
        result = source.load()

        assert result["status"] == "success"
        assert source.type_of() == "VARCHAR"
        assert source.values()[50000] == "n/a"
        assert source.values()[1] == "03/04/2026"


class TestWarningText:
    def test_a_newline_in_a_file_name_does_not_split_the_line(self, source: DateSource) -> None:
        source.write("line\nbreak.csv", "1,03/04/2026")
        warnings = source.load()["date_warnings"]

        assert len(warnings) == 1
        assert "\n" not in warnings[0] and "break.csv" in warnings[0]

    def test_a_no_break_space_in_a_file_name_shows_as_a_space(self, source: DateSource) -> None:
        source.write("sales\u00a0march.csv", "1,03/04/2026")
        text = source.load()["date_warnings"][0]

        assert "sales march.csv" in text

    def test_the_example_matches_a_twelve_hour_clock(self, source: DateSource) -> None:
        source.write("a.csv", "1,03/04/2026 10:11:12 PM")
        text = source.load()["date_warnings"][0]

        assert "%I:%M:%S %p" in text and "%H" not in text

    def test_the_example_for_two_digit_years_has_two_digit_years(self, source: DateSource) -> None:
        source.write("a.csv", "1,05/06/26")
        text = source.load()["date_warnings"][0]

        assert "'%d/%m/%y'" in text
