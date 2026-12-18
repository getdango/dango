"""tests/unit/test_file_source_replaced_files.py

A file replaced by one with an older or equal modification time is loaded again.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader

# A whole number of seconds plus a fraction, as a file system with fine timestamps stores it
LOADED_NS = 1_780_000_000_654_321_000
SECOND = 1_000_000_000


class _Source:
    """A one-file source with a real warehouse."""

    def __init__(self, root: Path) -> None:
        data = root / "files"
        data.mkdir()
        self.file = data / "sales.csv"
        self.db = root / "w.duckdb"
        self.loader = CSVLoader(root, self.db)
        self.config = CSVSourceConfig(directory=data, file_pattern="*.csv")

    def write(self, amount: str, mtime_ns: int) -> None:
        self.file.write_text(f"id,amount\n1,{amount}\n", encoding="utf-8")
        os.utime(self.file, ns=(mtime_ns, mtime_ns))

    def load(self) -> dict[str, Any]:
        return self.loader.load("sales", self.config, "raw_sales")

    def query(self, sql: str) -> list[tuple]:
        conn = duckdb.connect(str(self.db))
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def amount(self) -> int:
        return self.query("SELECT amount FROM raw_sales.sales")[0][0]


@pytest.fixture()
def source(tmp_path: Path) -> _Source:
    source = _Source(tmp_path)
    source.write("100", LOADED_NS)
    assert source.load()["new"] == 1
    return source


@pytest.mark.unit
class TestReplacedFileIsLoaded:
    @pytest.mark.parametrize(
        ("amount", "offset_ns"),
        [
            ("9999", -86_400 * 30 * SECOND),  # older, another size
            ("200", -86_400 * 30 * SECOND - 7 * SECOND),  # older, same size
            ("200", -3 * SECOND),  # only a little older
            ("200", -(3600 * SECOND + 3 * SECOND)),  # not a whole time-zone step
            ("200", -30 * 3600 * SECOND),  # further back than any time-zone change
            ("9999", 0),  # same time, another size
            ("9999", -3600 * SECOND),  # a time-zone step, another size
        ],
    )
    def test_replaced(self, source: _Source, amount: str, offset_ns: int) -> None:
        source.write(amount, LOADED_NS + offset_ns)

        result = source.load()

        assert (result["status"], result["updated"]) == ("success", 1)
        assert source.amount() == int(amount)
        assert source.query("SELECT COUNT(*) FROM raw_sales.sales") == [(1,)]
        assert source.load()["skipped"] == 1  # recorded: not loaded again


@pytest.mark.unit
class TestUnchangedFileIsNotLoadedAgain:
    @pytest.mark.parametrize(
        "offset_ns",
        [
            0,
            -654_321_000,  # an archive that keeps whole seconds only
            -1_654_321_000,  # a file system that keeps even seconds only
            -3600 * SECOND,  # the computer's time zone moved west
            -(5 * 3600 + 45 * 60) * SECOND,
        ],
    )
    def test_not_reloaded(self, source: _Source, offset_ns: int) -> None:
        source.write("100", LOADED_NS + offset_ns)

        assert source.load()["skipped"] == 1

    def test_metadata_without_a_size_does_not_reload(self, source: _Source) -> None:
        conn = duckdb.connect(str(source.db))
        conn.execute("UPDATE _dango_file_metadata SET file_size = NULL")
        conn.close()

        assert source.load()["skipped"] == 1

    def test_newer_file_is_still_loaded(self, source: _Source) -> None:
        source.write("200", LOADED_NS + 1000)

        assert source.load()["updated"] == 1
        assert source.amount() == 200
