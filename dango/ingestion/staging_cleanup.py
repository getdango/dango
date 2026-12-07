"""dango/ingestion/staging_cleanup.py

Which dlt staging schemas (`<dataset>_staging`) the end of a sync may drop, which sources a sync
must refuse because of them, when a load must not run because its staging schema holds other data,
and when a staged full refresh must not run because it would drop a schema it did not make. dlt
loads merge and replace tables there first. The end of a sync drops only a schema shaped like
dlt's staging, under the dbt lock and its source's sync lock, and never a schema a configured
source loads into: source `a_staging` writes `raw_a_staging`, dlt's staging name for source `a`,
and dlt empties same-named tables there after every sync of `a`, so `a` is not synced then.

No schema is dropped with CASCADE. Tables are dropped one by one and then the schema, which DuckDB
refuses while anything else is in it or depends on it. Only a table dlt's record of the schema
names is taken to be dlt's: without a record that can be read, everything is kept. Local code: runs
on Windows, macOS and Linux.
"""

from __future__ import annotations

import base64
import json
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from dango.config.loader import ConfigLoader
from dango.config.models import DataSource
from dango.config.source_checks import staging_collisions
from dango.config.source_datasets import claimed_schemas, schemas_of
from dango.ingestion.interrupts import reraise_if_interrupt
from dango.ingestion.source_lock import source_sync_lock
from dango.logging import get_logger
from dango.utils.dbt_lock import DbtLock, DbtLockError
from dango.validation import quote_identifier

logger = get_logger(__name__)

__all__ = [
    "MergeStagingRefused",
    "drop_merge_staging_schemas",
    "drop_refresh_staging_schemas",
    "drop_staging_after_sync",
    "ensure_staging_tables",
    "merge_staging_refusal",
    "staged_refresh_claim_refusal",
    "staged_refresh_content_refusal",
    "staging_collision_refusals",
    "staging_schemas_to_drop",
]

# dlt creates this table in the same transaction as the other tables of a schema it writes
_DLT_VERSION_TABLE = "_dlt_version"
# dlt records every load in this table of a dataset; its staging schemas never have it
_DLT_LOADS_TABLE = "_dlt_loads"
# dlt's own tables
_DLT_TABLES = (_DLT_VERSION_TABLE, _DLT_LOADS_TABLE, "_dlt_pipeline_state")


def _claimed_by_configuration(project_root: Path, given: Iterable[DataSource]) -> set[str] | None:
    """Schemas the configured sources and the sources of this sync may write to (None: unknown)."""
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("staging_cleanup_config_unreadable", error_type=type(exc).__name__)
        return None
    return claimed_schemas([*configured, *given])


def staging_schemas_to_drop(
    schemas: Iterable[str],
    succeeded: Iterable[str],
    project_root: Path,
    given: Iterable[DataSource],
) -> list[str]:
    """The `*_staging` schemas of *schemas* that belong to a source that synced and that no source claims.

    A schema qualifies when its name without `_staging` (and without a `raw_` prefix) is a source that
    succeeded; it is kept when any configured source, enabled or not, or any of the sources *given*
    to this sync may write to it. When the configuration cannot be read nothing is dropped.
    """
    done = set(succeeded)
    candidates = [
        name
        for name in schemas
        if (base := name.removesuffix("_staging")) in done or base.removeprefix("raw_") in done
    ]
    if not candidates:
        return []
    claimed = _claimed_by_configuration(project_root, given)
    if claimed is None:
        return []
    kept = [name for name in candidates if name.casefold() in claimed]
    if kept:
        logger.debug("staging_schema_kept_a_source_loads_into_it", schemas=kept)
    return [name for name in candidates if name.casefold() not in claimed]


def _tables_in(connection: Any, schema: str) -> list[str]:
    """The tables and views of *schema*."""
    rows = connection.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE lower(table_schema) = lower(?) ORDER BY table_name",
        [schema],
    ).fetchall()
    return [str(row[0]) for row in rows]


def _is_merge_staging(tables: Iterable[str]) -> bool:
    """Whether a schema holding *tables* is dlt's merge staging: `_dlt_version`, no `_dlt_loads`."""
    names = {table.lower() for table in tables}
    return _DLT_VERSION_TABLE in names and _DLT_LOADS_TABLE not in names


def _recorded_tables(connection: Any, schema: str) -> set[str] | None:
    """Lower-case names of the tables dlt recorded writing in *schema* (None: no record to read).

    `_dlt_version` holds every version of the schema dlt wrote there, as JSON, or compressed when
    it is too long for a text column. Any other failure to read it raises.
    """
    import duckdb  # lazy, as in the runner

    table = f"{quote_identifier(schema)}.{quote_identifier(_DLT_VERSION_TABLE)}"
    try:
        rows = connection.execute('SELECT "schema" FROM query_table(?)', [table]).fetchall()
        names = set(_DLT_TABLES)
        for (stored,) in rows:
            try:
                stored = zlib.decompress(base64.b64decode(stored, validate=True)).decode("utf-8")
            except ValueError:
                pass  # not base64: plain JSON
            names.update(str(name).lower() for name in json.loads(stored)["tables"])
    except (duckdb.BinderException, zlib.error, ValueError, KeyError, TypeError):
        return None
    return names if rows else None


def _not_dlts(connection: Any, schema: str, tables: list[str]) -> list[str]:
    """Those of *tables* (all the tables and views of *schema*) not shown to be dlt's.

    Without a `_dlt_version` that holds a record that can be read, that is all of them.
    """
    if _DLT_VERSION_TABLE not in {table.lower() for table in tables}:
        return tables
    recorded = _recorded_tables(connection, schema)
    return tables if recorded is None else [t for t in tables if t.lower() not in recorded]


def _drop_tables(connection: Any, schema: str, tables: Iterable[str]) -> None:
    """Drop *tables* of *schema* one by one, `_dlt_version` last: what is left stays recognisable."""
    for table in sorted(tables, key=lambda name: name.lower() == _DLT_VERSION_TABLE):
        connection.execute(f"DROP TABLE {quote_identifier(schema)}.{quote_identifier(table)}")


def _drop_if_merge_staging(connection: Any, schema: str) -> bool:
    """Drop *schema* if it is empty or holds only what dlt's merge staging holds."""
    import duckdb  # lazy, as in the runner

    drop = f"DROP SCHEMA IF EXISTS {quote_identifier(schema)}"
    try:
        # Without CASCADE DuckDB refuses a schema that holds anything (table, view, sequence,
        # macro or type), so this only ever removes an empty one
        connection.execute(drop)
        return True
    except duckdb.DependencyException:
        pass
    tables = _tables_in(connection, schema)
    if not _is_merge_staging(tables) or _not_dlts(connection, schema, tables):
        logger.debug("staging_schema_kept_not_merge_staging", schema=schema)
        return False
    # All or nothing: dlt does not recreate a table its `_dlt_version` still records
    connection.execute("BEGIN TRANSACTION")
    try:
        _drop_tables(connection, schema, tables)
        connection.execute(drop)
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    return True


def drop_merge_staging_schemas(connection: Any, schemas: Iterable[str]) -> list[str]:
    """Drop those of *schemas* that are shaped like dlt's merge staging; return the dropped ones.

    A name alone does not show who made a schema: a hand-made schema, or the kept data of a removed
    source called `<x>_staging`, has the same name as the merge staging of source `x`. What dlt
    leaves there is `_dlt_version` plus copies of the merged tables, or nothing when a load was
    interrupted before creating them. A schema holding anything else (or that something elsewhere
    depends on) is kept whole, as is one that cannot be read.
    An empty schema made by hand cannot be told apart from an empty one left by dlt.
    """
    dropped = []
    for schema in schemas:
        try:
            if _drop_if_merge_staging(connection, schema):
                dropped.append(schema)
        except Exception as exc:
            logger.debug("staging_schema_kept_on_error", schema=schema, error=type(exc).__name__)
    return dropped


def drop_staging_after_sync(
    project_root: Path,
    succeeded: Iterable[str],
    given: Iterable[DataSource],
    connect: Callable[[], Any],
) -> list[str]:
    """Drop the staging schemas of the sources of this sync that *succeeded*; return the dropped ones.

    Holds each such source's sync lock and the dbt lock (every load holds it), so it never runs
    during a load: a source another sync has started since keeps its schema, and while another
    write holds the dbt lock nothing is dropped (no wait; the next successful sync drops it). A
    lock that cannot be made at all (no `.dango/state` folder) does not stop it.
    """
    with ExitStack() as held:
        free = [
            name
            for name in succeeded
            if held.enter_context(source_sync_lock(project_root, name)) is None
        ]
        if not free:
            return []
        try:
            lock = DbtLock(project_root, source="sync", operation="staging-cleanup")
        except OSError as exc:
            logger.warning("staging_cleanup_lock_unavailable", error_type=type(exc).__name__)
        else:
            try:
                lock.acquire(timeout=0)
            except DbtLockError:
                logger.debug("staging_cleanup_skipped_warehouse_busy")
                return []
            held.callback(lock.release)
        connection = connect()
        held.callback(connection.close)
        rows = connection.execute(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name LIKE '%\\_staging' ESCAPE '\\'"
        ).fetchall()
        candidates = staging_schemas_to_drop([row[0] for row in rows], free, project_root, given)
        return drop_merge_staging_schemas(connection, candidates)


def drop_refresh_staging_schemas(connection: Any, schemas: Iterable[str]) -> None:
    """Remove what a staged full refresh made in *schemas*, and each schema that is then empty.

    dlt's tables go even when something else keeps the schema, so that no staged row is carried into
    a later refresh. Tables dlt did not make, other objects, and what depends on them, stay.
    """
    import duckdb  # lazy, as in the runner

    for schema in schemas:
        tables = _tables_in(connection, schema)
        others = set(_not_dlts(connection, schema, tables))
        _drop_tables(connection, schema, [t for t in tables if t not in others])
        try:
            connection.execute(f"DROP SCHEMA IF EXISTS {quote_identifier(schema)}")
        except duckdb.DependencyException:
            logger.debug("refresh_staging_schema_kept_not_empty", schema=schema)


class MergeStagingRefused(Exception):
    """A load that must not run; the message is what the user is told."""


def _clients_of_waiting_packages(pipeline: Any) -> Iterator[tuple[str, Any, Any]]:
    """``(load id, schema, client)`` per waiting package; settings as `pipeline.load()` has them."""
    from dlt.common.configuration import inject_section
    from dlt.common.configuration.specs.config_section_context import ConfigSectionContext

    for load_id in pipeline.list_normalized_load_packages():
        schema = pipeline._get_load_storage().normalized_packages.load_schema(load_id)
        context = ConfigSectionContext(pipeline_name=pipeline.pipeline_name, sections=("load",))
        with inject_section(context):
            yield load_id, schema, pipeline._get_destination_clients(schema)[0]


def _client_of(pipeline: Any, schema: Any) -> Any:
    """dlt's destination client for *schema*, with settings resolved as `pipeline.load()` does."""
    from dlt.common.configuration import inject_section
    from dlt.common.configuration.specs.config_section_context import ConfigSectionContext

    context = ConfigSectionContext(pipeline_name=pipeline.pipeline_name, sections=("load",))
    with inject_section(context):
        return pipeline._get_destination_clients(schema)[0]


def staging_dataset_name(pipeline: Any, load_id: str) -> str:
    """The schema dlt uses for merge staging when it loads the package *load_id* (asked of dlt)."""
    schema = pipeline._get_load_storage().normalized_packages.load_schema(load_id)
    return str(_client_of(pipeline, schema).config.normalize_staging_dataset_name(schema))


def _staging_schemas_of_load(pipeline: Any) -> list[str]:
    """The schemas dlt will create or change tables in as staging when it loads *pipeline*'s packages.

    Asked of dlt itself for every package waiting to be loaded, older ones included: dlt sets the
    staging schema up for each table it knows that loads through it, with new rows or without.
    """
    from dlt.common.schema.utils import has_table_seen_data

    found: list[str] = []
    for _, schema, client in _clients_of_waiting_packages(pipeline):
        if any(
            has_table_seen_data(schema.tables[table])
            and client.should_load_data_to_staging_dataset(table)
            for table in schema.data_table_names()
        ):
            found.append(client.config.normalize_staging_dataset_name(schema))
    return list(dict.fromkeys(found))


def ensure_staging_tables(pipeline: Any) -> None:
    """Create the staging tables the waiting packages load into that do not exist yet.

    dlt skips that set-up in two cases left by 1.0.14 (which loaded replace tables straight into
    the live table): a package a load already started, and a staging schema that already records
    the same schema version. The load would then fail on every try. For a package 1.0.14 started,
    a replace table whose job finished has its rows only in the live table (emptied when the
    package started), and dlt copies every table of the chain from staging at the end: so its
    staging table is made as a copy of the live table, in one statement. Call it under the dbt
    lock, after `merge_staging_refusal`: it only adds tables, to a schema that check allowed.
    """
    from dlt.common.schema.utils import get_write_disposition, has_table_seen_data

    storage = pipeline._get_load_storage()
    for load_id, schema, client in _clients_of_waiting_packages(pipeline):
        # as `_staging_schemas_of_load`: dlt makes no staging table for a table without data yet
        tables = [
            table
            for table in schema.data_table_names()
            if has_table_seen_data(schema.tables[table])
            and client.should_load_data_to_staging_dataset(table)
        ]
        if not tables:
            continue
        finished: set[str] = set()
        if storage.begin_schema_update(load_id) is None:  # dlt already set this package up
            jobs = storage.normalized_packages.get_load_package_jobs(load_id)
            finished = {job.table_name for job in jobs["completed_jobs"]}
        refill = [
            table
            for table in tables
            if table in finished and get_write_disposition(schema.tables, table) == "replace"
        ]
        live = {table: client.sql_client.make_qualified_table_name(table) for table in refill}
        with client, client.with_staging_dataset():
            client.initialize_storage()
            missing = {name for name, columns in client.get_storage_tables(refill) if not columns}
            for table in refill:
                if table in missing:
                    staged = client.sql_client.make_qualified_table_name(table)
                    client.sql_client.execute_sql(
                        f"CREATE TABLE {staged} AS SELECT * FROM {live[table]}"
                    )
            # forced: compare with the tables really there, even when the version is recorded
            client.update_stored_schema(
                only_tables=[*tables, schema.version_table_name], force=True
            )


def merge_staging_refusal(
    pipeline: Any, source_name: str, warehouse: Callable[[], Path], connect: Callable[[], Any]
) -> str | None:
    """Why the pending load of *source_name* must not run (None: it may).

    dlt empties the staging tables it loads into, and the end-of-sync cleanup takes a schema holding
    `_dlt_version` and no `_dlt_loads` for dlt's own. So a schema the load uses as staging must be
    absent, empty or already of that shape: anything else (the data kept from a removed source,
    tables made by hand) is not this load's to change. A schema that cannot be read refuses too.
    A warehouse that cannot be opened, or a package dlt cannot make sense of (an unsupported load
    setting, say), raises as the load itself would: the load does not run. Call it under the dbt
    lock.
    """
    schemas = _staging_schemas_of_load(pipeline)
    if not schemas or not warehouse().exists():
        return None
    connection = connect()
    try:
        for schema in schemas:
            tables = _tables_in(connection, schema)
            if tables and not _is_merge_staging(tables):
                own = [table for table in tables if not table.startswith("_dlt_")] or tables
                shown = ", ".join(own[:5]) + (f" and {len(own) - 5} more" if len(own) > 5 else "")
                return (
                    f"Source '{source_name}' was not synced: dlt loads this source's new rows "
                    f"into the schema {schema} first, and that schema holds data dlt did not put "
                    f"there ({shown}), for example the data kept from a removed source. Nothing "
                    "was written to the warehouse. Copy what you need to keep into another "
                    f"schema, drop the schema {schema}, then sync again."
                )
    except Exception as exc:
        reraise_if_interrupt(exc)
        logger.debug("merge_staging_check_failed", error_type=type(exc).__name__)
        return (
            f"Source '{source_name}' was not synced: Dango could not check the staging schema this "
            "load would use. Nothing was written to the warehouse. Make sure the warehouse can be "
            "read and no other program is holding it, then sync again."
        )
    finally:
        connection.close()
    return None


def _names(claimants: list[str]) -> str:
    quoted = ", ".join(f"'{name}'" for name in claimants)
    return f"source {quoted}" if len(claimants) == 1 else f"sources {quoted}"


def staging_collision_refusals(project_root: Path, given: Iterable[DataSource]) -> dict[str, str]:
    """Why a source of *given* must not sync, by source name (empty: every source may sync).

    A source whose dlt staging schema is claimed by another configured source (enabled or not) or by
    another source of this sync is refused: dlt first loads its new rows there (merge and replace
    tables) and empties the claimant's same-named tables after every sync. The claimant is not
    refused. When the configuration cannot be read, only the sources of this sync are compared.
    """
    listed = list(given)
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("staging_collision_config_unreadable", error_type=type(exc).__name__)
        configured = []
    by_name = {source.name: source for source in [*configured, *listed]}
    wanted = {source.name for source in listed}
    claims: dict[str, dict[str, list[str]]] = {}
    for claimant, owner, schema in staging_collisions(by_name.values()):
        if owner in wanted:
            claims.setdefault(owner, {}).setdefault(schema, []).append(claimant)
    return {
        owner: (
            f"Source '{owner}' was not synced: dlt first loads its new rows into "
            + " and into ".join(
                f"{schema}, the schema of {_names(sorted(names))}"
                for schema, names in sorted(by_schema.items())
            )
            + ", and empties same-named tables there. "
            "Rename one of the two sources, or set another dataset_name on one of them."
        )
        for owner, by_schema in claims.items()
    }


def staged_refresh_claim_refusal(
    project_root: Path, source_name: str, schemas: Iterable[str], given: Iterable[DataSource]
) -> str | None:
    """Why *source_name* must not run a staged full refresh using *schemas* (None: no claim on them).

    The refresh drops *schemas*, so it is refused when another configured source (enabled or not) or
    another source of this sync may write to one, and when the configuration cannot be read.
    """
    listed = list(schemas)
    try:
        configured = ConfigLoader(project_root).load_sources_config().sources
    except Exception as exc:
        logger.debug("staged_refresh_config_unreadable", error_type=type(exc).__name__)
        return (
            f"Source '{source_name}' was not fully refreshed: .dango/sources.yml could not be read, "
            f"so Dango cannot tell whether another source loads into {listed[0]}, which a full "
            "refresh drops. Nothing was changed. Fix the file and run the refresh again."
        )
    others = [source for source in [*configured, *given] if source.name != source_name]
    claims = [
        (schema, sorted({s.name for s in others if schema.casefold() in schemas_of(s)}))
        for schema in listed
    ]
    claimed = [f"{schema}, the schema of {_names(names)}" for schema, names in claims if names]
    if not claimed:
        return None
    return (
        f"Source '{source_name}' was not fully refreshed: a full refresh stages its reload in "
        + " and in ".join(claimed)
        + f", and drops {'that schema' if len(claimed) == 1 else 'those schemas'}. "
        "Nothing was changed. Rename one of the two sources, or set another dataset_name on one "
        "of them. A sync without --full-refresh is not affected."
    )


def staged_refresh_content_refusal(
    connection: Any, source_name: str, schemas: Iterable[str]
) -> str | None:
    """Why the staged full refresh must not use one of *schemas* (None: nothing foreign in them).

    A schema left by an earlier refresh is empty or holds dlt's `_dlt_version` table and the tables
    it records. Other tables or views were not made by a refresh. Data that dlt itself loaded cannot
    be told apart from a leftover; sources.yml is what protects that (`staged_refresh_claim_refusal`).
    """
    for schema in schemas:
        tables = _not_dlts(connection, schema, _tables_in(connection, schema))
        if not tables:
            continue
        shown = ", ".join(tables[:5]) + (f" and {len(tables) - 5} more" if len(tables) > 5 else "")
        return (
            f"Source '{source_name}' was not fully refreshed: a full refresh drops the schema "
            f"{schema}, which holds tables that no earlier refresh made ({shown}). Nothing was "
            "changed. Copy what you need out of that schema, drop that schema, then run the "
            "refresh again."
        )
    return None
