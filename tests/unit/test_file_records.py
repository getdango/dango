"""tests/unit/test_file_records.py

The rules of ``dango/ingestion/file_records.py`` on their own: who may delete rows by file name
(the loader and the upload page share it), and when records and rows disagree.
"""

from __future__ import annotations

import os
from pathlib import Path

import duckdb
import pytest

from dango.ingestion.file_records import (
    DISAGREE_ERROR_TYPE,
    may_delete_rows,
    records_disagree,
    refusal_before_sync,
)
from dango.web.source_file_guard import DeletableFile, rows_belong_to_file

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("records", "own", "untracked_ok", "expected"),
    [
        ([("/s/a/x.csv", "loaded")], {"/s/a/x.csv"}, False, True),
        ([("/s/a/x.csv", "loaded"), ("/s/b/x.csv", "updated")], {"/s/a/x.csv"}, False, False),
        ([("/s/a/x.csv", "loaded"), ("/s/b/x.csv", None)], {"/s/a/x.csv"}, False, False),
        (
            [("/s/a/x.csv", "loaded"), ("/s/b/x.csv", "loaded")],
            {"/s/a/x.csv", "/s/b/x.csv"},
            False,
            True,
        ),
        ([("/s/a/x.csv", "deleted"), ("/s/b/x.csv", "loaded")], {"/s/a/x.csv"}, False, False),
        ([("/s/a/x.csv", "deleted")], {"/s/a/x.csv"}, False, False),
        ([("/s/a/x.csv", "deleted")], {"/s/a/x.csv"}, True, True),
        ([("/s/a/y.csv", "loaded")], {"/s/a/x.csv"}, False, False),
        ([], set(), True, True),
    ],
)
def test_rows_go_by_name_only_for_every_live_record_of_the_name(
    records, own, untracked_ok, expected
) -> None:
    assert (
        may_delete_rows(records, "x.csv", own.__contains__, untracked_ok=untracked_ok) is expected
    )


@pytest.mark.parametrize("name_shared", [False, True])
@pytest.mark.parametrize(
    "records",
    [
        [],
        [("{d}/a/x.csv", "loaded")],
        [("{d}/b/x.csv", "loaded")],
        [("{d}/a/x.csv", "loaded"), ("{d}/b/x.csv", "loaded")],
        [("{d}/a/x.csv", "deleted"), ("{d}/b/x.csv", "loaded")],
        [("{d}/a/x.csv", "loaded"), ("{d}/b/x.csv", "deleted")],
        [("{d}/b/x.csv", "deleted")],
    ],
)
def test_the_upload_page_keeps_its_rule(tmp_path: Path, records, name_shared) -> None:
    """The route's rule as #888 wrote it: tracked here, or nobody tracks it and no file shares it."""
    (tmp_path / "a").mkdir()
    entry = tmp_path / "a" / "x.csv"
    entry.write_text("id\n1\n", encoding="utf-8")
    # native separators, as the loader records them
    records = [(os.path.normpath(p.format(d=tmp_path)), s) for p, s in records]
    live = [p for p, s in records if s != "deleted"]
    expected = all(p == str(entry) for p in live) if live else not name_shared
    deletable = DeletableFile(path=entry, name_shared=name_shared)
    assert rows_belong_to_file(records, deletable) is expected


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
