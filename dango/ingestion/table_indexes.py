"""dango/ingestion/table_indexes.py

Keeps the user's indexes on a table that a staged ``--full-refresh`` replaces.

The staged full refresh of a dlt source swaps each table in with ``DROP TABLE`` and
``CREATE TABLE ... AS SELECT`` inside one transaction, which loses every index on it.
``replace_table()`` reads each index's statement (``duckdb_indexes().sql``) before the drop. A
table with indexes is created empty, its indexes are made again, and then the rows are inserted.
This order matters: DuckDB checks a ``UNIQUE`` index made in the same transaction only at
``COMMIT``, but checks an insert into an indexed table at once. An index the new rows break, or
one on a column they no longer have, raises ``IndexNotKept``. The caller then rolls back, so
nothing changes. The message names the index and the type of DuckDB's error, never DuckDB's own
text, which can quote row values. A table with no index is swapped exactly as before.
"""

from __future__ import annotations

import duckdb


class IndexNotKept(Exception):
    """An index on a refreshed table could not be made again on the new rows."""


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def user_indexes(db: duckdb.DuckDBPyConnection, schema: str, table: str) -> list[tuple[str, str]]:
    """``(index name, CREATE INDEX statement)`` of each index on *schema.table*."""
    rows = db.execute(
        "SELECT index_name, sql FROM duckdb_indexes() WHERE database_name = current_database() "
        "AND lower(schema_name) = lower(?) AND lower(table_name) = lower(?) AND sql IS NOT NULL "
        "ORDER BY index_name",
        [schema, table],
    ).fetchall()
    return [(str(name), str(sql)) for name, sql in rows]


def _not_kept(schema: str, table: str, names: list[str], why: str, exc: Exception) -> IndexNotKept:
    listed = ", ".join(names)
    drops = " or ".join(f"DROP INDEX {_quoted(schema)}.{_quoted(n)}" for n in names)
    return IndexNotKept(
        f"the index {listed} on {schema}.{table} would be lost: {why} (DuckDB "
        f"{type(exc).__name__}). No table was changed. Fix the source data, or drop the index "
        f"with {drops} on data/warehouse.duckdb, then run the full refresh again."
    )


def replace_table(db: duckdb.DuckDBPyConnection, schema: str, table: str, staging: str) -> None:
    """Replace *schema.table* with *staging.table*, keeping its indexes (inside a transaction)."""
    target = f"{_quoted(schema)}.{_quoted(table)}"
    source = f"{_quoted(staging)}.{_quoted(table)}"
    indexes = user_indexes(db, schema, table)
    db.execute(f"DROP TABLE IF EXISTS {target}")
    if not indexes:
        db.execute(f"CREATE TABLE {target} AS SELECT * FROM {source}")
        return
    db.execute(f"CREATE TABLE {target} AS SELECT * FROM {source} LIMIT 0")
    for name, sql in indexes:
        try:
            db.execute(sql)
        except duckdb.BinderException as exc:  # a column it uses is gone, or has another type
            why = "it uses a column the new rows do not have, or the new rows do not fit it"
            raise _not_kept(schema, table, [name], why, exc) from None
        except duckdb.Error as exc:
            raise _not_kept(schema, table, [name], "the new rows do not fit it", exc) from None
    try:
        db.execute(f"INSERT INTO {target} SELECT * FROM {source}")
    except duckdb.ConstraintException as exc:
        unique = [n for n, sql in indexes if "UNIQUE" in sql.upper().split(" INDEX ")[0]]
        raise _not_kept(
            schema, table, unique or [n for n, _ in indexes], "the new rows break it", exc
        ) from None
