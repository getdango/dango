"""tests/unit/test_file_source_type_fit.py

A later file whose column type differs from the table's is loaded only when no value changes:
a cast that rounds, drops digits, drops a time or drops fields is a type mismatch (real DuckDB reads).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from dango.config.models import CSVSourceConfig
from dango.ingestion.csv_loader import CSVLoader


class Env:
    """A loader, a data directory and a warehouse in a temp folder."""

    def __init__(self, root: Path, pattern: str = "*.csv") -> None:
        self.db = root / "data" / "warehouse.duckdb"
        self.db.parent.mkdir(parents=True)
        self.dir = root / "files"
        self.dir.mkdir()
        self.loader = CSVLoader(root, self.db)
        self.config = CSVSourceConfig(directory=self.dir, file_pattern=pattern)

    def put(self, name: str, text: str) -> None:
        (self.dir / name).write_text(text, encoding="utf-8")

    def sync(self, **kw: Any) -> dict[str, Any]:
        return self.loader.load("x", self.config, "raw_x", **kw)

    def rows(self, column: str) -> list[Any]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return [
                r[0] for r in con.execute(f'SELECT "{column}" FROM raw_x.x ORDER BY 1').fetchall()
            ]
        finally:
            con.close()

    def files(self) -> list[str]:
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            return sorted(
                r[0].split("/")[-1]
                for r in con.execute("SELECT file_path FROM _dango_file_metadata").fetchall()
            )
        finally:
            con.close()


@pytest.fixture()
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def _refused(result: dict[str, Any]) -> None:
    assert result["status"] == "error"
    assert "type mismatch" in result["error"]


LOSSY = [
    pytest.param("amount\n10\n20\n", "amount\n10.50\n0.99\n", [10, 20], id="double-into-bigint"),
    pytest.param("zip\n12345\n", "zip\n01234\n00501\n", [12345], id="leading-zeros"),
    pytest.param("n\n1\n2\n", "n\n2.9\n", [1, 2], id="decimal-into-int"),
]


@pytest.mark.unit
class TestLossyCastsAreMismatches:
    @pytest.mark.parametrize(("first", "second", "kept"), LOSSY)
    def test_later_sync_refuses_and_keeps_rows(
        self, env: Env, first: str, second: str, kept: list[Any]
    ) -> None:
        column = first.split("\n")[0]
        env.put("a.csv", first)
        assert env.sync()["status"] == "success"
        env.put("b.csv", second)
        _refused(env.sync())
        assert env.rows(column) == kept
        assert env.files() == ["a.csv"]

    def test_timestamp_into_date_refused(self, env: Env) -> None:
        env.put("a.csv", "d\n2026-01-01\n")
        env.sync()
        env.put("b.csv", "d\n2026-01-02 23:59:59\n")
        _refused(env.sync())
        assert len(env.rows("d")) == 1

    def test_same_batch_refused_with_and_without_the_flag(self, tmp_path: Path) -> None:
        for flag in (False, True):
            env = Env(tmp_path / str(flag))
            env.put("a.csv", "amount\n10\n20\n")
            env.put("b.csv", "amount\n10.50\n0.99\n")
            _refused(env.sync(allow_schema_changes=flag))
            assert env.rows("amount") == [10, 20]
            assert env.files() == ["a.csv"]

    def test_later_sync_with_the_flag_still_refused(self, env: Env) -> None:
        env.put("a.csv", "amount\n10\n20\n")
        env.sync()
        env.put("b.csv", "amount\n10.50\n")
        _refused(env.sync(allow_schema_changes=True))
        assert env.rows("amount") == [10, 20]

    def test_error_text_names_the_column_and_never_a_value(self, env: Env) -> None:
        env.put("a.csv", "zip\n12345\n")
        env.sync()
        env.put("b.csv", "zip\n01234\n")
        error = env.sync()["error"]
        assert "'zip'" in error and "b.csv" in error
        assert "01234" not in error

    def test_updated_file_that_turns_lossy_is_refused(self, env: Env) -> None:
        env.put("a.csv", "n\n1\n2\n")
        env.sync()
        env.put("a.csv", "n\n1\n2.5\n3\n")
        _refused(env.sync())
        assert env.rows("n") == [1, 2]

    @pytest.mark.parametrize(
        ("first", "second", "pattern"),
        [
            pytest.param(
                '[{"id":1,"addr":{"city":"x"}}]',
                '[{"id":2,"addr":{"city":"y","zip":"1"}}]',
                "*.json",
                id="struct-with-new-field",
            ),
            pytest.param(
                '[{"id":1,"a":[{"c":"x"}]}]',
                '[{"id":2,"a":[{"c":"y","z":"1"}]}]',
                "*.json",
                id="list-of-structs-with-new-field",
            ),
        ],
    )
    def test_json_field_the_table_lacks_is_refused(
        self, tmp_path: Path, first: str, second: str, pattern: str
    ) -> None:
        env = Env(tmp_path, pattern)
        env.put("a.json", first)
        assert env.sync()["status"] == "success"
        env.put("b.json", second)
        _refused(env.sync())
        assert env.rows("id") == [1]


@pytest.mark.unit
class TestLosslessCastsStillLoad:
    @pytest.mark.parametrize(
        ("first", "second", "column", "count"),
        [
            pytest.param("n\n1\n2\n", "n\n10.0\n", "n", 3, id="whole-doubles-into-bigint"),
            pytest.param("d\n2026-01-01\n", "d\n2026-01-02 00:00:00\n", "d", 2, id="midnight"),
            pytest.param("v\nabc\nx1\n", "v\n5\n6\n", "v", 4, id="numbers-into-text"),
            pytest.param("n\n1.5\n2.5\n", "n\n3\n4\n", "n", 4, id="bigint-into-double"),
        ],
    )
    def test_value_survives_the_round_trip(
        self, env: Env, first: str, second: str, column: str, count: int
    ) -> None:
        env.put("a.csv", first)
        env.sync()
        env.put("b.csv", second)
        result = env.sync()
        assert result["status"] == "success", result
        assert len(env.rows(column)) == count

    def test_struct_with_fewer_fields_loads(self, tmp_path: Path) -> None:
        env = Env(tmp_path, "*.json")
        env.put("a.json", '[{"id":1,"addr":{"city":"x","zip":"1"}}]')
        env.sync()
        env.put("b.json", '[{"id":2,"addr":{"city":"y"}}]')
        assert env.sync()["status"] == "success"
        assert env.rows("id") == [1, 2]
