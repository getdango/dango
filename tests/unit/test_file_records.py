"""tests/unit/test_file_records.py

The rules of ``dango/ingestion/file_records.py`` on their own: when records and rows disagree.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from dango.ingestion.file_records import (
    DISAGREE_ERROR_TYPE,
    records_disagree,
    refusal_before_sync,
)

pytestmark = pytest.mark.unit


def _warehouse(
    tmp_path: Path, rows: dict[str | None, int], records: list[tuple]
) -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(str(tmp_path / "w.duckdb"))
    conn.execute("CREATE SCHEMA raw_s")
    conn.execute("CREATE TABLE raw_s.s (id INTEGER, _dango_filename VARCHAR)")
    conn.execute(
        "CREATE TABLE _dango_file_metadata (source_name VARCHAR, file_path VARCHAR, "
        "rows_loaded BIGINT, status VARCHAR)"
    )
    for name, count in rows.items():
        for i in range(count):
            conn.execute("INSERT INTO raw_s.s VALUES (?, ?)", [i, name])
    for record in records:
        conn.execute("INSERT INTO _dango_file_metadata VALUES ('s', ?, ?, ?)", list(record))
    return conn


@pytest.mark.parametrize(
    ("rows", "records", "names"),
    [
        ({"a.csv": 2}, [("/d/a.csv", 2, "loaded")], None),
        ({"a.csv": 5}, [("/d/1/a.csv", 2, "loaded"), ("/d/2/a.csv", 3, "updated")], None),
        ({"a.csv": 2}, [("/d/a.csv", 2, "loaded"), ("/d/o/a.csv", 9, "deleted")], None),
        ({}, [("/d/a.csv", 2, "deleted")], None),
        ({"a.csv": 1}, [("/d/a.csv", 2, "loaded")], ["a.csv"]),
        ({"a.csv": 2, "z.csv": 1}, [("/d/a.csv", 2, "loaded")], ["z.csv"]),
        ({"a.csv": 2, None: 1}, [("/d/a.csv", 2, "loaded")], ["rows with no file name"]),
        ({"a.csv": 2}, [("/d/a.csv", None, "loaded")], ["a.csv"]),
        ({}, [("/d/a.csv", None, "loaded")], ["a.csv"]),  # a count no version writes: unprovable
        ({}, [("/d/a.csv", 2, "loaded")], ["a.csv"]),
        ({"a.csv": 2}, [("/d/a.csv", 2, None)], None),
    ],
)
def test_records_and_rows_are_compared_per_file_name(tmp_path, rows, records, names) -> None:
    conn = _warehouse(tmp_path, rows, records)
    try:
        found = records_disagree(conn, "s", "raw_s.s", True)
    finally:
        conn.close()
    assert (found.names if found else None) == names


@pytest.mark.parametrize(
    ("records", "gone", "names"),
    [
        ([("/d/b.csv", 2, "loaded")], ["/d/b.csv"], None),
        ([("/d/b.csv", 2, "loaded")], [], ["b.csv"]),
        # two live records of one name: the run's deletes cannot settle it, so it stays checked
        ([("/d/x/b.csv", 2, "loaded"), ("/d/y/b.csv", 1, "loaded")], ["/d/x/b.csv"], ["b.csv"]),
        (
            [("/d/x/b.csv", 2, "loaded"), ("/d/y/b.csv", 1, "loaded")],
            ["/d/x/b.csv", "/d/y/b.csv"],
            ["b.csv"],
        ),
    ],
)
def test_a_gone_name_is_left_out_only_with_one_live_record(tmp_path, records, gone, names) -> None:
    conn = _warehouse(tmp_path, {"a.csv": 1}, [("/d/a.csv", 1, "loaded"), *records])
    try:
        found = records_disagree(conn, "s", "raw_s.s", True, gone)
    finally:
        conn.close()
    assert (found.names if found else None) == names


def test_a_refusal_writes_nothing_and_closes_the_connection(tmp_path) -> None:
    conn = _warehouse(tmp_path, {"a.csv": 1}, [("/d/a.csv", 2, "loaded")])

    result = refusal_before_sync(
        conn,
        tmp_path,
        source_name="s",
        target_schema="raw_s",
        table_name="s",
        table_exists=True,
        files_left=True,
        allow_empty_replace=True,
    )

    assert result is not None and result["error_type"] == DISAGREE_ERROR_TYPE
    assert "a.csv" in result["error"] and "--full-refresh" in result["error"]
    with pytest.raises(duckdb.ConnectionException):
        conn.execute("SELECT 1")
    check = duckdb.connect(str(tmp_path / "w.duckdb"), read_only=True)
    try:
        assert check.execute("SELECT count(*) FROM raw_s.s").fetchone() == (1,)
    finally:
        check.close()
