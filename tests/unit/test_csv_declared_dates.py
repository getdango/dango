"""tests/unit/test_csv_declared_dates.py

A file source can declare its date format; with none declared, reading is unchanged and
ambiguous dates are reported.
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from dango.config.models import DataSource, LocalFilesSourceConfig, SourceType
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.utils.sync_history import load_sync_history
from tests.factories.csv_dates import NAME, DateSource

pytestmark = pytest.mark.unit


@pytest.fixture()
def source(tmp_path: Path) -> DateSource:
    return DateSource(tmp_path)


def _declared(tmp_path: Path, **settings: str) -> DateSource:
    return DateSource(tmp_path, **settings)


class TestUndeclaredReadingIsUnchanged:
    """With no setting DuckDB's own guess decides, exactly as before."""

    def test_ambiguous_dates_are_read_day_first(self, source: DateSource) -> None:
        source.write("a.csv", "1,03/04/2026", "2,05/06/2026")
        source.load()

        assert source.values() == {1: date(2026, 4, 3), 2: date(2026, 6, 5)}

    def test_two_digit_years_are_whatever_duckdb_guesses(self, source: DateSource) -> None:
        source.write("a.csv", "1,05/06/26", "2,07/08/26")
        source.load()

        assert source.values() == {1: date(2005, 6, 26), 2: date(2007, 8, 26)}

    def test_iso_dates_are_read_as_dates(self, source: DateSource) -> None:
        source.write("a.csv", "1,2026-06-05")
        source.load()

        assert source.values() == {1: date(2026, 6, 5)}
        assert source.type_of() == "DATE"

    def test_files_are_still_read_one_at_a_time(self, source: DateSource) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")
        source.load()

        assert source.values() == {1: date(2026, 6, 5), 2: date(2026, 6, 25)}


class TestUndeclaredWarnings:
    def test_day_and_month_both_twelve_or_below_is_reported(self, source: DateSource) -> None:
        source.write("a.csv", "1,03/04/2026", "2,05/06/2026")
        result = source.load()

        assert result["status"] == "success"
        assert len(result["date_warnings"]) == 1
        text = result["date_warnings"][0]
        for part in (NAME, "a.csv", "'d'", "date_format", "--full-refresh"):
            assert part in text
        assert "date_format" in source.output and "a.csv" in source.output

    def test_two_digit_years_are_reported(self, source: DateSource) -> None:
        source.write("a.csv", "1,25/06/26", "2,26/07/26")
        result = source.load()

        assert "two-digit" in result["date_warnings"][0]
        assert "a.csv" in result["date_warnings"][0]

    def test_files_that_disagree_are_reported(self, source: DateSource) -> None:
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")
        result = source.load()

        joined = " ".join(result["date_warnings"])
        assert "a.csv" in joined and "b.csv" in joined and "disagree" in joined

    @pytest.mark.parametrize(
        "rows",
        [
            ["1,2026-06-05", "2,2026-06-25"],
            ["1,25/06/2026", "2,03/04/2026"],  # a day above 12 settles the order
            ["1,06/25/2026", "2,03/04/2026"],
            ["1,5.6.2026", "2,13.6.2026"],
            ["1,"],
        ],
    )
    def test_no_report_when_the_order_is_clear(self, source: DateSource, rows: list[str]) -> None:
        source.write("a.csv", *rows)
        result = source.load()

        assert result["date_warnings"] == []
        assert "date_format" not in source.output

    def test_text_that_is_not_a_date_is_not_reported(self, source: DateSource) -> None:
        source.write("a.csv", "1,see 03/04/2026", "2,n/a", header="id,note")
        result = source.load()

        assert result["date_warnings"] == []

    def test_a_file_loaded_earlier_is_not_reported_again(self, source: DateSource) -> None:
        source.write("a.csv", "1,03/04/2026")
        assert "date_warnings" in source.load()
        source.write("b.csv", "2,2026-06-05")
        assert source.load()["date_warnings"] == []

    def test_json_files_are_not_looked_at(self, tmp_path: Path) -> None:
        src = DateSource(tmp_path)
        (src.data / "a.json").write_text('[{"id": 1, "d": "03/04/2026"}]', encoding="utf-8")
        src.config = LocalFilesSourceConfig(directory=src.data, file_pattern="*")
        result = src.load()

        assert result["status"] == "success"
        assert "date_warnings" not in result

    def test_the_history_entry_carries_the_warning(self, tmp_path: Path) -> None:
        uploads = tmp_path / "uploads"
        uploads.mkdir()
        (uploads / "a.csv").write_text("id,d\n1,03/04/2026\n", encoding="utf-8")
        files = LocalFilesSourceConfig(directory=uploads, file_pattern="*.csv")
        data_source = DataSource(name=NAME, type=SourceType.LOCAL_FILES, local_files=files)

        result = DltPipelineRunner(tmp_path).run_source(data_source)

        assert result["status"] == "success"
        entry = load_sync_history(tmp_path, NAME, limit=1)[0]
        assert "a.csv" in entry["date_warnings"][0]
        assert "date_format" in entry["date_warnings"][0]


class TestDeclaredDateFormat:
    @pytest.mark.parametrize(
        ("setting", "expected"),
        [
            ("%d/%m/%Y", {1: date(2026, 4, 3), 2: date(2026, 6, 5)}),
            ("%m/%d/%Y", {1: date(2026, 3, 4), 2: date(2026, 5, 6)}),
        ],
    )
    def test_ambiguous_dates_follow_the_setting(
        self, tmp_path: Path, setting: str, expected: dict
    ) -> None:
        source = _declared(tmp_path, date_format=setting)
        source.write("a.csv", "1,03/04/2026", "2,05/06/2026")
        result = source.load()

        assert result["status"] == "success"
        assert source.values() == expected
        assert source.type_of() == "DATE"
        assert result["date_warnings"] == []

    @pytest.mark.parametrize(
        ("setting", "expected"),
        [
            ("%d/%m/%y", {1: date(2026, 6, 5), 2: date(2026, 8, 7)}),
            ("%m/%d/%y", {1: date(2026, 5, 6), 2: date(2026, 7, 8)}),
            ("%y/%m/%d", {1: date(2005, 6, 26), 2: date(2007, 8, 26)}),
        ],
    )
    def test_two_digit_years_follow_the_setting(
        self, tmp_path: Path, setting: str, expected: dict
    ) -> None:
        source = _declared(tmp_path, date_format=setting)
        source.write("a.csv", "1,05/06/26", "2,07/08/26")
        source.load()

        assert source.values() == expected

    def test_every_file_follows_the_setting(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%m/%d/%Y")
        source.write("a.csv", "1,05/06/2026")
        source.write("b.csv", "2,06/25/2026")
        source.load()

        assert source.values() == {1: date(2026, 5, 6), 2: date(2026, 6, 25)}

    def test_a_file_added_later_follows_the_setting(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%m/%d/%Y")
        source.write("a.csv", "1,05/06/2026")
        source.load()
        source.write("b.csv", "2,07/08/2026")
        source.load()

        assert source.values() == {1: date(2026, 5, 6), 2: date(2026, 7, 8)}

    def test_an_updated_file_follows_the_setting(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%m/%d/%Y")
        source.write("a.csv", "1,05/06/2026")
        source.load()
        source.write("a.csv", "1,07/08/2026", "2,09/10/2026")
        assert source.load()["updated"] == 1

        assert source.values() == {1: date(2026, 7, 8), 2: date(2026, 9, 10)}

    def test_blank_values_stay_empty_and_unpadded_values_load(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,3/4/2026", "2,", "3, 13/04/2026 ")
        source.load()

        assert source.values() == {1: date(2026, 4, 3), 2: None, 3: date(2026, 4, 13)}

    def test_iso_columns_are_read_as_before(self, tmp_path: Path) -> None:
        declared = _declared(tmp_path, date_format="%d/%m/%Y")
        declared.write("a.csv", "1,2026-06-05,03/04/2026", header="id,iso,d")
        declared.load()
        plain = DateSource(tmp_path / "plain")
        plain.write("a.csv", "1,2026-06-05,03/04/2026", header="id,iso,d")
        plain.load()

        for source in (declared, plain):
            assert str(source.values("iso")[1])[:10] == "2026-06-05"
        assert declared.type_of("iso") in ("DATE", "TIMESTAMP")

    def test_other_columns_keep_their_types(self, tmp_path: Path) -> None:
        declared = _declared(tmp_path, date_format="%d/%m/%Y")
        declared.write("a.csv", "1,03/04/2026,1.5,x", header="id,d,price,name")
        declared.load()
        plain = DateSource(tmp_path / "plain")
        plain.write("a.csv", "1,03/04/2026,1.5,x", header="id,d,price,name")
        plain.load()

        for column in ("id", "price", "name"):
            assert declared.type_of(column) == plain.type_of(column)

    def test_odd_column_and_file_names_work(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("o'brien [red].csv", "1,03/04/2026", header='id,"we""ird, d"')
        result = source.load()

        assert result["status"] == "success"
        assert source.values('we"ird, d') == {1: date(2026, 4, 3)}

    def test_the_first_load_and_a_later_sync_agree_on_the_table(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%m/%d/%Y")
        source.write("a.csv", "1,06/25/2026")
        source.load()
        source.write("b.csv", "2,07/26/2026")
        assert source.load()["status"] == "success"

        assert source.values() == {1: date(2026, 6, 25), 2: date(2026, 7, 26)}
        assert source.type_of() == "DATE"


class TestDeclaredFormatIsStrict:
    def test_a_value_that_does_not_match_fails_that_file_only(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026")
        source.write("b.csv", "2,03/04/2026", "3,13/25/2026")
        result = source.load()

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert source.values() == {1: date(2026, 4, 3)}

    def test_a_bad_file_with_other_problems_does_not_stop_the_good_ones(
        self, tmp_path: Path
    ) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026")
        source.load()
        source.write("b.csv", "2,13/25/2026,extra", header="id,d,more")
        source.write("c.csv", "3,05/06/2026")
        result = source.load()

        assert result["status"] == "partial"
        assert [f["file"] for f in result["failed_files"]] == ["b.csv"]
        assert source.values() == {1: date(2026, 4, 3), 3: date(2026, 6, 5)}

    def test_a_bad_value_far_down_a_large_file_is_found(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        rows = [f"{i},03/04/2026" for i in range(1, 30001)] + ["30001,13/25/2026"]
        source.write("a.csv", *rows)
        result = source.load()

        assert result["status"] == "error"
        assert "row 30001" in result["failed_files"][0]["reason"]

    def test_the_reason_names_the_file_column_and_row_but_no_value(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026", "2,13/25/2026")
        result = source.load()

        reason = result["failed_files"][0]["reason"]
        for part in ("'d'", "date_format", "%d/%m/%Y", "row 2"):
            assert part in reason
        for text in (reason, result["error"], source.output):
            assert "13/25/2026" not in text

    def test_month_first_values_fail_a_day_first_setting(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,06/25/2026")
        result = source.load()

        assert result["status"] == "error"
        assert result["failed_files"][0]["file"] == "a.csv"
        assert "06/25/2026" not in result["error"] + source.output

    def test_iso_values_in_a_declared_date_column_fail_too(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026", "2,2026-06-05")
        result = source.load()

        assert result["status"] == "error"
        assert "2026-06-05" not in result["error"] + source.output

    def test_an_updated_file_that_does_not_match_keeps_its_old_rows(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026")
        source.load()
        source.write("a.csv", "1,13/25/2026", "2,05/06/2026")
        result = source.load()

        assert result["status"] == "error"
        assert source.values() == {1: date(2026, 4, 3)}

    def test_a_failed_file_is_tried_again_after_it_is_fixed(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,13/25/2026")
        assert source.load()["status"] == "error"
        source.write("a.csv", "1,13/04/2026")
        assert source.load()["status"] == "success"

        assert source.values() == {1: date(2026, 4, 13)}

    def test_a_column_that_is_not_all_dates_is_left_as_text(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026", "2,n/a")
        result = source.load()

        assert result["status"] == "success"
        assert source.type_of() == "VARCHAR"
        assert source.values() == {1: "03/04/2026", 2: "n/a"}


class TestDeclaredTimestampFormat:
    @pytest.mark.parametrize(
        ("setting", "expected"),
        [
            ("%d/%m/%Y %H:%M:%S", datetime(2026, 4, 3, 10, 11, 12)),
            ("%m/%d/%Y %H:%M:%S", datetime(2026, 3, 4, 10, 11, 12)),
        ],
    )
    def test_date_time_columns_follow_the_setting(
        self, tmp_path: Path, setting: str, expected: datetime
    ) -> None:
        source = _declared(tmp_path, timestamp_format=setting)
        source.write("a.csv", "1,03/04/2026 10:11:12")
        source.load()

        assert source.values()[1] == expected
        assert source.type_of() == "TIMESTAMP"

    def test_month_first_times_beyond_the_twelfth_load_as_times(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, timestamp_format="%m/%d/%Y %H:%M:%S")
        source.write("a.csv", "1,06/25/2026 10:11:12")
        source.load()

        assert source.values() == {1: datetime(2026, 6, 25, 10, 11, 12)}

    def test_twelve_hour_clock_and_two_digit_years(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, timestamp_format="%d/%m/%y %I:%M %p")
        source.write("a.csv", "1,05/06/26 10:11 PM")
        source.load()

        assert source.values() == {1: datetime(2026, 6, 5, 22, 11)}

    def test_a_value_that_does_not_match_fails_the_file(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, timestamp_format="%d/%m/%Y %H:%M:%S")
        source.write("a.csv", "1,13/25/2026 10:11:12")
        result = source.load()

        assert result["status"] == "error"
        assert "timestamp_format" in result["failed_files"][0]["reason"]
        assert "13/25/2026" not in result["error"] + source.output

    def test_dates_and_times_each_follow_their_own_setting(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%m/%d/%Y", timestamp_format="%m/%d/%Y %H:%M")
        source.write("a.csv", "1,05/06/2026,05/06/2026 10:11", header="id,d,at")
        source.load()

        assert source.values() == {1: date(2026, 5, 6)}
        assert source.values("at") == {1: datetime(2026, 5, 6, 10, 11)}

    def test_times_are_still_reported_when_only_dates_are_declared(self, tmp_path: Path) -> None:
        source = _declared(tmp_path, date_format="%d/%m/%Y")
        source.write("a.csv", "1,03/04/2026,03/04/2026 10:11:12", header="id,d,at")
        result = source.load()

        assert "'at'" in result["date_warnings"][0]
        assert "timestamp_format" in result["date_warnings"][0]
        assert "'d'" not in result["date_warnings"][0]
