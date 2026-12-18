"""tests/unit/test_file_source_promotion_guards.py

Guards of the lossless type check (review r4): a value shaped like a date that is not a real
date, a timestamp with an offset, or true/false against a number never counts as fitting a type;
a file the check cannot read, or a check that fails, has no say.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.ingestion.csv_loader import CSVLoader
from tests.unit.test_file_source_promotion import ROWS, Env


@pytest.mark.unit
class TestInvalidDatesAreNotDates:
    """A value shaped like a date that is not a real date keeps the column text (review r4 M1)."""

    @pytest.mark.parametrize(
        "odd",
        ["2024-02-30", "1900-02-29", "2024-13-01", "2024-01-07 25:00:00", "2024-01-07 23:59:60"],
    )
    def test_two_files_load_as_text(self, tmp_path: Path, odd: str) -> None:
        env = Env(tmp_path)
        env.put("a.csv", ["2024-01-05", "2024-01-06"])
        env.put("b.csv", ["2024-01-07 10:00:00", odd])
        result = env.sync()
        assert result["status"] == "success", result
        assert env.type_of() == "VARCHAR"
        assert env.values() == ["2024-01-05", "2024-01-06", "2024-01-07 10:00:00", odd]

    def test_a_late_invalid_date_in_a_lone_file_loads_as_text(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        values = ["2024-01-05"] * ROWS + ["2024-02-30"]
        env.put("a.csv", values)
        assert env.sync()["status"] == "success"
        assert env.type_of() == "VARCHAR"
        assert env.values()[-2:] == ["2024-01-05", "2024-02-30"]

    def test_empty_cells_still_promote(self, tmp_path: Path) -> None:
        env = Env(tmp_path)
        (env.dir / "a.csv").write_bytes(b"id,v\n1,10\n2,\n")
        (env.dir / "b.csv").write_bytes(b"id,v\n3,1.5\n4,\n")
        assert env.sync()["status"] == "success"
        assert env.type_of() == "DOUBLE"
        assert env.query("SELECT id, v FROM raw_x.x ORDER BY id") == [
            (1, 10.0),
            (2, None),
            (3, 1.5),
            (4, None),
        ]


@pytest.mark.unit
class TestTypesThatChangeTheMeaningDoNotFit:
    """Offset timestamps and true/false against numbers are a type mismatch (review r4 H1, M2)."""

    CASES = [
        pytest.param(
            ["2024-01-01 10:00:00"],
            ["2024-01-01 10:00:00+02", "2024-01-02 10:00:00+02"],
            id="offset-into-timestamp",
        ),
        pytest.param([1, 2], ["true", "false"], id="true-false-into-bigint"),
        pytest.param(["true", "false"], [1, 0], id="numbers-into-boolean"),
    ]

    @pytest.mark.parametrize(("first", "later"), CASES)
    def test_a_plain_sync_refuses_the_file(
        self, tmp_path: Path, first: list[Any], later: list[Any]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", first)
        assert env.sync()["status"] == "success"
        kept = env.values()
        env.put("b.csv", later)
        result = env.sync()
        assert result["status"] == "error"
        assert "type mismatch" in result["error"]
        assert env.values() == kept

    @pytest.mark.parametrize(("first", "later"), CASES)
    def test_a_full_refresh_changes_the_type_and_says_so(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], first: list[Any], later: list[Any]
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", first)
        assert env.sync()["status"] == "success"
        live = env.type_of()
        env.put("a.csv", later)
        capsys.readouterr()
        result = env.build()
        shown = capsys.readouterr().out
        assert result["status"] == "success", result
        now = env.type_of(table="x_build")
        assert now != live
        assert result["type_changes"] == [f"v: {live} -> {now}"]
        assert shown.count("Column type changed") == 1


@pytest.mark.unit
class TestAFileThatCannotBeCheckedHasNoSay:
    """A file the check cannot read, or a check that fails, never counts as fitting (r4 L1)."""

    def test_an_unreadable_value_check_keeps_the_column_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dango.ingestion.csv_loader as loader_module

        real = loader_module.value_shapes

        def failing(conn: Any, source: str, columns: list[str]) -> Any:
            if "b.csv" in source:
                raise duckdb.IOException("injected")
            return real(conn, source, columns)

        monkeypatch.setattr(loader_module, "value_shapes", failing)
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        assert env.type_of() == "VARCHAR"
        assert env.values() == ["1", "2", "1.5"]

    def test_a_failing_fit_check_does_not_keep_the_live_type(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        (env.dir / "b.csv").unlink()

        def failing(*_args: Any) -> int:
            raise duckdb.IOException("injected")

        monkeypatch.setattr(CSVLoader, "_column_verdict", failing)
        result = env.build()
        assert result["status"] == "success", result
        assert result["type_changes"] == ["v: DOUBLE -> BIGINT"]
        assert env.values(table="x_build") == [1, 2]

    def test_a_file_whose_column_cannot_be_read_again_does_not_fit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env = Env(tmp_path)
        env.put("a.csv", [1, 2])
        env.put("b.csv", ["1.5"])
        assert env.sync()["status"] == "success"
        (env.dir / "b.csv").unlink()
        real_fits = CSVLoader._fits_type
        checking: list[bool] = []

        def fits(self: CSVLoader, *args: Any) -> bool:
            checking.append(True)
            try:
                return real_fits(self, *args)
            finally:
                checking.pop()

        real_types = CSVLoader._read_types

        def types(self: CSVLoader, conn: Any, filepath: str) -> dict[str, str]:
            return {} if checking else real_types(self, conn, filepath)

        monkeypatch.setattr(CSVLoader, "_fits_type", fits)
        monkeypatch.setattr(CSVLoader, "_read_types", types)
        result = env.build()
        assert result["type_changes"] == ["v: DOUBLE -> BIGINT"]

    def test_no_value_in_any_file_gives_no_type(self) -> None:
        from dango.ingestion.csv_type_fit import lossless_type

        assert lossless_type([(0, True, True, True, True), (0, True, True, True, True)]) is None
        assert lossless_type([(1, True, True, True, True), None]) is None
