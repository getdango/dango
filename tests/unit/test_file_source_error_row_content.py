"""tests/unit/test_file_source_error_row_content.py

A file load error never carries row contents: reasons, results, history, activity and output.
"""

from __future__ import annotations

import traceback
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest
from rich.console import Console

from dango.config.models import CSVSourceConfig, LocalFilesSourceConfig
from dango.ingestion.csv_loader import CSVLoader
from dango.ingestion.dlt_runner import DltPipelineRunner
from dango.utils.sync_history import load_sync_history
from tests.factories.partial_file_source import NAME, make_source

pytestmark = pytest.mark.unit

CELL = "SECRETCELL"
# enough good rows that the bad one lies past DuckDB's type-sniffing sample
GOOD_ROWS = "".join(f"{i},{i}\n" for i in range(30000))
EOLS = {"lf": "\n", "crlf": "\r\n", "cr": "\r"}
BAD_LINE = "line 30002"

# shape -> (bytes of the bad tail, words the reason must contain)
CSV_SHAPES = {
    "conversion": (f"30001,{CELL}\n".encode(), ('column "b"', "BIGINT")),
    "extra_column": (f"30001,2,{CELL}\n".encode(), ("expected 2", "found 3")),
    "short_row": (f"{CELL}\n".encode(), ('column "a"',)),
    "quoted_newline": (f'30001,"one {CELL}\ntwo {CELL}"\n'.encode(), ('column "b"',)),
    "open_quote": (f'30001,"{CELL}\n'.encode(), ()),
    "bad_encoding": (f"30001,{CELL}".encode() + b"\xe9\xff\n", ()),
    "long_line": (f"30001,{CELL * 300000}\n".encode(), ()),
}


@pytest.fixture
def out() -> Iterator[StringIO]:
    buf = StringIO()
    with patch("dango.ingestion.csv_loader.console", Console(file=buf, width=20000)):
        yield buf


@pytest.fixture
def data(tmp_path: Path) -> Path:
    d = tmp_path / "uploads"
    d.mkdir()
    return d


def _write(path: Path, head: str, tail: bytes, eol: str) -> None:
    raw = head.encode() + tail
    path.write_bytes(raw.replace(b"\n", eol.encode()))


def _loader(tmp_path: Path) -> CSVLoader:
    return CSVLoader(tmp_path, tmp_path / "w.duckdb")


def _csv(data: Path) -> CSVSourceConfig:
    return CSVSourceConfig(directory=data, file_pattern="*.csv")


def _assert_clean(*texts: object) -> None:
    for text in texts:
        assert "SECRET" not in str(text), str(text)[:600]


@pytest.mark.parametrize("eol", sorted(EOLS))
@pytest.mark.parametrize("shape", sorted(CSV_SHAPES))
def test_a_failed_csv_file_is_named_without_its_rows(shape, eol, tmp_path, data, out) -> None:
    loader = _loader(tmp_path)
    (data / "a.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert loader.load("src", _csv(data), "raw_src")["status"] == "success"
    tail, words = CSV_SHAPES[shape]
    _write(data / "b.csv", "a,b\n" + GOOD_ROWS, tail, EOLS[eol])
    (data / "c.csv").write_text("a,b\n3,4\n", encoding="utf-8")

    result = loader.load("src", _csv(data), "raw_src")

    assert result["status"] == "partial", result
    (failed,) = result["failed_files"]
    _assert_clean(failed["reason"], result["error"], out.getvalue())
    assert failed["file"] == "b.csv"
    assert BAD_LINE in failed["reason"]
    for word in words:
        assert word in failed["reason"], failed["reason"]


JSON_SHAPES = {
    "wrong_type": f'{{"id": "{CELL}"}}',
    "not_an_object": f'["{CELL}"]',
    "unknown_key": f'{{"id": 1, "{CELL}": 2}}',
    "duplicate_key": f'{{"id": 1, "id": "{CELL}"}}',
    "malformed": f'{{"id": {CELL}',
}


@pytest.mark.parametrize("shape", sorted(JSON_SHAPES))
def test_a_failed_json_file_is_named_without_its_records(shape, tmp_path, data, out) -> None:
    loader = _loader(tmp_path)
    config = LocalFilesSourceConfig(directory=data, file_pattern="*.jsonl")
    (data / "a.jsonl").write_text('{"id":1}\n', encoding="utf-8")
    assert loader.load("src", config, "raw_src")["status"] == "success"
    good = "".join(f'{{"id":{i}}}\n' for i in range(30000))
    (data / "b.jsonl").write_text(good + JSON_SHAPES[shape] + "\n", encoding="utf-8")
    (data / "c.jsonl").write_text('{"id":3}\n', encoding="utf-8")

    result = loader.load("src", config, "raw_src")

    assert result["status"] == "partial", result
    (failed,) = result["failed_files"]
    _assert_clean(failed["reason"], result["error"], out.getvalue())
    assert failed["file"] == "b.jsonl"
    assert "line 3000" in failed["reason"], failed["reason"]


def _target(conn: duckdb.DuckDBPyConnection, columns: str) -> None:
    conn.execute(
        f"CREATE TABLE t ({columns}, _dango_filename VARCHAR, _dango_file_mtime TIMESTAMP, "
        "_dango_loaded_at TIMESTAMP, _dango_deleted BOOLEAN, _dango_file_path VARCHAR)"
    )


def _recorded(conn: duckdb.DuckDBPyConnection, loader: CSVLoader, path: str) -> None:
    """The file records a real load has, with *path* loaded: a reload or delete by name goes on
    to the statement under test (the loader checks that the name's rows are this file's)."""
    loader._setup_metadata_table(conn)
    conn.execute(
        "INSERT INTO _dango_file_metadata (source_name, file_path, rows_loaded, status) "
        "VALUES ('src', ?, 1, 'loaded')",
        [path],
    )


# DuckDB names the column after the quoted value (and not at all for a nested value): not read
NO_COLUMN = "a value does not match the column's type"

# column definition of the existing table, value in the file, words the reason must contain
INSERT_SHAPES = {
    "date": ("a DATE", CELL, NO_COLUMN),
    "timestamp": ("a TIMESTAMP", CELL, NO_COLUMN),
    "number": ("a BIGINT", CELL, NO_COLUMN),
    "list": ("a INTEGER[]", CELL, NO_COLUMN),
    "primary_key": ("a VARCHAR PRIMARY KEY", f"{CELL}\n{CELL}", "duplicate"),
    "check": ("a VARCHAR CHECK (a = 'z')", CELL, "CHECK"),
    "not_null": ("a VARCHAR NOT NULL, b VARCHAR", None, "NOT NULL"),
}


@pytest.mark.parametrize("shape", sorted(INSERT_SHAPES))
def test_a_row_the_table_refuses_is_not_quoted(shape, tmp_path, data, out) -> None:
    columns, value, word = INSERT_SHAPES[shape]
    header, rows = ("a,b", f",{CELL}") if value is None else ("a", value)
    (data / "b.csv").write_text(f"{header}\n{rows}\n", encoding="utf-8")
    loader = _loader(tmp_path)
    conn = duckdb.connect()
    _target(conn, columns)
    _recorded(conn, loader, str(data / "b.csv"))

    assert loader._load_new_file(conn, str(data / "b.csv"), "t", "src", True) is False
    assert loader._reload_updated_file(conn, str(data / "b.csv"), "t", "src", True) is False

    for failed in loader.failed_files:
        _assert_clean(failed["reason"])
        assert word in failed["reason"], failed["reason"]
        assert word != NO_COLUMN or 'column "' not in failed["reason"], failed["reason"]
    _assert_clean(out.getvalue())


def test_a_delete_refused_by_a_constraint_does_not_print_the_key(tmp_path, out) -> None:
    conn = duckdb.connect()
    conn.execute(
        "CREATE TABLE t (_dango_filename VARCHAR, a VARCHAR PRIMARY KEY, _dango_file_path VARCHAR)"
    )
    conn.execute(f"INSERT INTO t VALUES ('b.csv', '{CELL}', 'b.csv')")
    conn.execute("CREATE TABLE child (a VARCHAR REFERENCES t(a))")
    conn.execute(f"INSERT INTO child VALUES ('{CELL}')")
    loader = _loader(tmp_path)
    _recorded(conn, loader, "b.csv")

    assert loader._delete_file_data(conn, "b.csv", "t", "src") is False

    assert "Failed to delete b.csv" in out.getvalue()
    _assert_clean(out.getvalue())


def test_a_markup_like_column_name_prints_literally(tmp_path, data, out) -> None:
    _write(data / "b.csv", "a,[/x]\n" + GOOD_ROWS, f"30001,{CELL}\n".encode(), "\n")
    conn = duckdb.connect()
    loader = _loader(tmp_path)

    assert loader._load_new_file(conn, str(data / "b.csv"), "t", "src", True) is False

    assert 'column "[/x]"' in out.getvalue()
    _assert_clean(out.getvalue())


def test_table_creation_keeps_the_error_type_and_drops_the_text(tmp_path, data) -> None:
    # a value past the sample that does not fit is read in full now; bytes that are not text still fail
    _write(data / "b.csv", "a,b\n" + GOOD_ROWS, CSV_SHAPES["bad_encoding"][0], "\n")
    conn = duckdb.connect()

    with pytest.raises(duckdb.InvalidInputException) as caught:
        _loader(tmp_path)._create_table_from_file(conn, str(data / "b.csv"), "t", "src")

    _assert_clean(caught.value)
    assert str(caught.value).startswith("Failed to read b.csv: line 30002")
    # a logged traceback must not bring DuckDB's message back
    _assert_clean("".join(traceback.format_exception(caught.value)))


# a first line over DuckDB's line limit fails while the columns are read
def _unreadable_head(path: Path, eol: str) -> None:
    _write(path, "a,b\n", f"1,{CELL * 300000}\n".encode(), eol)


@pytest.mark.parametrize("eol", sorted(EOLS))
def test_a_file_whose_columns_cannot_be_read_is_not_quoted(eol, tmp_path, data, out) -> None:
    (data / "a.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    _unreadable_head(data / "b.csv", EOLS[eol])

    result = _loader(tmp_path).load("src", _csv(data), "raw_src")

    assert result["status"] == "partial", result
    _assert_clean(result["error"], out.getvalue())
    assert "b.csv" in result["error"] and "longer than" in result["error"]


@pytest.mark.parametrize("eol", sorted(EOLS))
@pytest.mark.parametrize(
    "bad", ["conversion", "unreadable_head"], ids=["table_creation", "column_read"]
)
def test_a_first_sync_failure_is_stored_without_rows(bad, eol, tmp_path, data, capsys) -> None:
    if bad == "conversion":
        _write(data / "b.csv", "a,b\n" + GOOD_ROWS, CSV_SHAPES["bad_encoding"][0], EOLS[eol])
    else:
        _unreadable_head(data / "b.csv", EOLS[eol])
    runner = DltPipelineRunner(tmp_path)

    result = runner.run_source(make_source("csv", data))

    # a file whose columns cannot be read is named as a failed file; a failing table creation raises
    assert result["status"] == ("failed" if bad == "conversion" else "error"), result
    history = load_sync_history(tmp_path, NAME, limit=1)[0]
    activity = (tmp_path / ".dango" / "logs" / "activity.jsonl").read_text(encoding="utf-8")
    printed = capsys.readouterr()
    _assert_clean(result["error"], history["error_message"], activity, printed.out, printed.err)
    assert "b.csv" in result["error"] and "line " in result["error"]
    assert result["error"] in history["error_message"]


def test_a_partial_sync_is_stored_without_rows(tmp_path, data, capsys) -> None:
    (data / "a.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    runner = DltPipelineRunner(tmp_path)
    source = make_source("local_files", data)
    assert runner.run_source(source)["status"] == "success"
    _write(data / "b.csv", "a,b\n" + GOOD_ROWS, f"30001,2,{CELL}\n".encode(), "\r\n")
    (data / "c.csv").write_text("a,b\n3,4\n", encoding="utf-8")
    capsys.readouterr()

    result = runner.run_source(source)

    assert result["status"] == "partial", result
    history = load_sync_history(tmp_path, NAME, limit=1)[0]
    activity = (tmp_path / ".dango" / "logs" / "activity.jsonl").read_text(encoding="utf-8")
    printed = capsys.readouterr()
    _assert_clean(result, history, activity, printed.out, printed.err)
    assert "b.csv" in history["error_message"] and BAD_LINE in history["error_message"]


# DuckDB's message, with text from the row that imitates DuckDB's own wording
def _imitating(problem: str) -> str:
    return (
        "Conversion Error: CSV Error on Line: 7\nOriginal Line: \n1,x\n"
        f"Column {CELL} is being converted as type BIGINT\n"
        f"Expected Number of Columns: 1 Found: 2\n{problem}\n"
        f"Possible fixes:\n  file = /tmp/{CELL}.csv"
    )


@pytest.mark.parametrize(
    "problem,word",
    [
        (
            'Error when converting column "b". Could not convert string "x" to \'BIGINT\'\n\n'
            "Column b is being converted as type BIGINT",
            'column "b"',
        ),
        ("Expected Number of Columns: 2 Found: 3", "expected 2"),
        ("Value with unterminated quote found.", "unterminated quote"),
        ("Some message a later DuckDB might add: " + CELL, "InvalidInputException"),
    ],
)
def test_row_text_that_imitates_the_error_is_not_taken(problem, word, tmp_path) -> None:
    loader = _loader(tmp_path)
    message = _imitating(problem)
    kind = duckdb.ConversionException
    if "InvalidInputException" in word:
        message = f"Invalid Input Error: CSV Error on Line: 7\n{problem}"
        kind = duckdb.InvalidInputException

    loader._record_failed_file(str(tmp_path / "b.csv"), kind(message))

    reason = loader.failed_files[0]["reason"]
    _assert_clean(reason)
    assert word in reason and "line 7" in reason, reason


def test_a_column_is_only_read_from_a_conversion_error(tmp_path) -> None:
    loader = _loader(tmp_path)
    message = (
        "Invalid Input Error: CSV Error on Line: 7\nOriginal Line: \n"
        f"Column {CELL} is being converted as type BIGINT\nSome later message."
    )

    loader._record_failed_file(str(tmp_path / "b.csv"), duckdb.InvalidInputException(message))

    _assert_clean(loader.failed_files[0]["reason"])


def test_any_error_in_the_schema_check_is_listed_without_its_text(tmp_path, data, out) -> None:
    loader = _loader(tmp_path)
    (data / "a.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert loader.load("src", _csv(data), "raw_src")["status"] == "success"
    (data / "b.csv").write_text("a,b\n3,4\n", encoding="utf-8")
    error = duckdb.ConversionException(f"Conversion Error: invalid date: {CELL}")

    with patch.object(CSVLoader, "_check_column_types", side_effect=error):
        result = loader.load("src", _csv(data), "raw_src", allow_schema_changes=True)

    assert result["status"] == "error" and "b.csv" in result["error"], result
    _assert_clean(result["error"], out.getvalue())


def test_a_secret_in_a_part_of_the_reason_is_masked(tmp_path) -> None:
    (tmp_path / ".env").write_text("K=ReasonPartSecret12345\n", encoding="utf-8")
    loader = _loader(tmp_path)

    loader._record_failed_file(str(tmp_path / "b.csv"), OSError(5, "x ReasonPartSecret12345"))

    assert "ReasonPartSecret12345" not in loader.failed_files[0]["reason"]


def test_a_value_that_imitates_the_cast_column_is_not_taken(tmp_path) -> None:
    loader = _loader(tmp_path)
    conn = duckdb.connect()
    conn.execute("CREATE TABLE t (a BIGINT)")
    value = f"x when casting from source column {CELL}\n"
    with pytest.raises(duckdb.ConversionException) as caught:
        conn.execute("INSERT INTO t SELECT v FROM (SELECT ? AS v) AS s", [value])

    loader._record_failed_file(str(tmp_path / "b.csv"), caught.value)

    _assert_clean(loader.failed_files[0]["reason"])


PHRASE = "when casting from source column"
NESTED_VALUES = {
    "list": ("[1, 2]", f'["{PHRASE} {CELL}"]'),
    "struct": ('{"x": 1}', f'{{"x": "{PHRASE} {CELL}"}}'),
}


@pytest.mark.parametrize("nested", sorted(NESTED_VALUES))
def test_a_nested_json_value_with_duckdbs_wording_is_not_taken(nested, tmp_path, data, out) -> None:
    first, second = NESTED_VALUES[nested]
    config = LocalFilesSourceConfig(directory=data, file_pattern="*.jsonl")
    loader = _loader(tmp_path)
    (data / "f1.jsonl").write_text(f'{{"a": 1, "b": {first}}}\n', encoding="utf-8")
    assert loader.load("src", config, "raw_src")["status"] == "success"
    (data / "f2.jsonl").write_text(f'{{"a": 2, "b": {second}}}\n', encoding="utf-8")

    result = loader.load("src", config, "raw_src")

    assert result["status"] == "error", result
    _assert_clean(result, out.getvalue())
    assert "f2.jsonl" in result["error"]


@pytest.mark.parametrize("tail", ["", "\n", " to INT64 when casting from source column b"])
def test_cast_wording_inside_a_value_is_not_taken(tail, tmp_path) -> None:
    loader = _loader(tmp_path)
    conn = duckdb.connect()
    conn.execute("CREATE TABLE t (a BIGINT)")
    value = f"x {PHRASE} {CELL}{tail}"
    with pytest.raises(duckdb.ConversionException) as caught:
        conn.execute("INSERT INTO t SELECT v FROM (SELECT ? AS v) AS s", [value])

    loader._record_failed_file(str(tmp_path / "b.csv"), caught.value)

    _assert_clean(loader.failed_files[0]["reason"])


LONG_HEADER = "How satisfied were you with " + "the overall experience of the service " * 7


def test_a_long_header_is_still_named(tmp_path, data) -> None:
    assert len(LONG_HEADER) > 200
    loader = _loader(tmp_path)
    (data / "a.csv").write_text(f"a,{LONG_HEADER}\n1,2\n", encoding="utf-8")
    assert loader.load("src", _csv(data), "raw_src")["status"] == "success"
    _write(data / "b.csv", f"a,{LONG_HEADER}\n" + GOOD_ROWS, f"30001,{CELL}\n".encode(), "\n")

    result = loader.load("src", _csv(data), "raw_src")

    reason = result["failed_files"][0]["reason"]
    _assert_clean(result)
    assert reason.startswith('line 30002, column "How satisfied were you'), reason


def test_a_long_header_does_not_let_row_text_pose_as_the_column(tmp_path, data) -> None:
    loader = _loader(tmp_path)
    (data / "a.csv").write_text(f"a,{LONG_HEADER}\n1,2\n", encoding="utf-8")
    assert loader.load("src", _csv(data), "raw_src")["status"] == "success"
    fake = f'"x\nColumn {CELL} is being converted as type BIGINT\ny"'
    _write(data / "b.csv", f"a,{LONG_HEADER}\n" + GOOD_ROWS, f"30001,{fake}\n".encode(), "\n")

    result = loader.load("src", _csv(data), "raw_src")

    assert result["status"] == "error", result
    _assert_clean(result)
    assert 'column "How satisfied' in result["failed_files"][0]["reason"]


def test_a_column_read_error_has_no_row_in_its_traceback(tmp_path, data) -> None:
    _unreadable_head(data / "b.csv", "\n")

    with pytest.raises(Exception, match="Failed to read file schema") as caught:
        _loader(tmp_path)._get_file_columns(duckdb.connect(), str(data / "b.csv"))

    _assert_clean("".join(traceback.format_exception(caught.value)))


@pytest.mark.parametrize(
    "error",
    [
        duckdb.Error(f"Some Error: {CELL}"),
        ValueError(f"could not convert string to float: '{CELL}'"),
        UnicodeDecodeError("utf-8", CELL.encode(), 0, 1, CELL),
        RuntimeError(f"bad row {CELL}"),
    ],
    ids=["duckdb", "value", "encoding", "runtime"],
)
def test_an_unknown_error_is_named_by_its_type_only(error, tmp_path) -> None:
    loader = _loader(tmp_path)

    loader._record_failed_file(str(tmp_path / "b.csv"), error)

    reason = loader.failed_files[0]["reason"]
    _assert_clean(reason)
    assert type(error).__name__ in reason, reason


@pytest.mark.parametrize(
    "error,word",
    [
        (
            duckdb.IOException(
                'IO Error: Cannot open file "/p/b.csv": The process cannot access the file '
                "because it is being used by another process."
            ),
            "being used by another process",
        ),
        (duckdb.IOException("IO Error: Could not write: No space left on device"), "No space left"),
        (PermissionError(13, "Permission denied", "/p/b.csv"), "Permission denied"),
        (duckdb.OutOfMemoryException("Out of Memory Error: failed"), "memory"),
        (duckdb.InvalidInputException("Invalid Input Error: No magic bytes found at"), "Parquet"),
    ],
    ids=["in_use", "disk_full", "permission", "memory", "parquet"],
)
def test_a_problem_that_is_not_about_a_row_stays_clear(error, word, tmp_path) -> None:
    loader = _loader(tmp_path)

    loader._record_failed_file(str(tmp_path / "b.csv"), error)

    reason = loader.failed_files[0]["reason"]
    assert word in reason, reason
    assert "/p/" not in reason
