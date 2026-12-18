"""dango/ingestion/csv_loader.py

Incremental file loading with metadata tracking.

Supports CSV, JSON, JSONL, and Parquet formats via DuckDB's native readers.
"""

import contextlib
import os
from collections import defaultdict
from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import duckdb
from rich.console import Console
from rich.markup import escape

from dango.config.models import CSVSourceConfig
from dango.exceptions import CSVSchemaMismatchError
from dango.ingestion.csv_date_types import DateReading
from dango.ingestion.csv_date_warnings import plan_dates
from dango.ingestion.csv_dates import DateSettings
from dango.ingestion.csv_late_values import (
    TIME_KINDS,
    changed_dates_and_times,
    converting_column,
    csv_text_columns,
    is_big_enough,
    json_has_late_value,
    json_text_columns,
    late_quote,
)
from dango.ingestion.csv_read_options import (
    can_read_wider,
    is_blank_file,
    read_expression,
    shape_problem,
)
from dango.ingestion.csv_type_fit import (
    FITS,
    TEXT,
    Shape,
    changed_where,
    lossless_type,
    mismatch_text,
    settled_type,
    unconvertible_where,
    value_shapes,
)
from dango.ingestion.file_error_text import FileReadError, describe_file_error
from dango.ingestion.file_key_rebase import rebase_keys
from dango.ingestion.file_keys import (
    FillPlace,
    below_setting,
    file_key,
    fill_file_keys,
    fill_needed,
)
from dango.ingestion.file_listing import FileListing, list_source_files
from dango.ingestion.file_records import refusal_before_sync
from dango.ingestion.interrupts import (
    is_interrupt,
    reraise_current_if_interrupt,
    reraise_if_interrupt,
)
from dango.utils.error_text import redacted_error_text, rich_error_text
from dango.validation import quote_identifier

console = Console()
# alias of a whole row of a file: a query that counts it reads every column, which DuckDB 1.5 needs
# to report bytes that are not UTF-8 past its sample (reading only some columns fails with an
# internal error that closes the database)
_ROW = "__dango_row"

DUPLICATE_FILENAME_ERROR_TYPE = "duplicate_filenames"

# A file that failed to load is named in the sync result with a short reason.
_MAX_REASON_CHARS = 200
_MAX_LISTED_FAILED_FILES = 5

# Archives and some file systems keep a file's time to whole or even seconds only
_MTIME_ROUNDING = timedelta(seconds=2)
# Recorded times are local time, so a time-zone change moves them by a multiple of this
_TIMEZONE_STEP = timedelta(minutes=15)
_MAX_TIMEZONE_SHIFT = timedelta(hours=26)

# DuckDB read functions keyed by file extension
SUPPORTED_READ_FUNCTIONS: dict[str, str] = {
    ".csv": "read_csv_auto",
    ".json": "read_json_auto",
    ".jsonl": "read_json_auto",
    ".ndjson": "read_json_auto",
    ".parquet": "read_parquet",
}


def _file_changed(
    metadata: dict[str, Any], loaded_mtime: datetime, loaded_size: int | None
) -> bool:
    """True if a loaded file differs from the one recorded, by time or by size.

    A replacement that keeps both the size and the time (within the allowances here) is not seen.
    """
    if metadata["mtime"] > loaded_mtime:
        return True
    if loaded_size is not None and metadata["size"] != loaded_size:
        return True
    older_by = loaded_mtime - metadata["mtime"]
    if older_by <= _MTIME_ROUNDING:
        return False
    timezone_shift = older_by <= _MAX_TIMEZONE_SHIFT and not older_by % _TIMEZONE_STEP
    return not timezone_shift


# What a file whose column names hold control characters (UTF-16 without a mark, a binary file) says
_NOT_TEXT_REASON = "the file is not text (its column names hold control characters)"


def _has_control_character(name: str) -> bool:
    """True if *name* has a control character other than tab, line feed or carriage return."""
    return any((ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 127 for ch in name)


class CSVLoader:
    """
    Incremental CSV loader with metadata tracking

    Handles:
    - Incremental file loading (only process changed files)
    - File classification (new/updated/unchanged/deleted)
    - Transactional safety (load-first-then-delete pattern)
    - Metadata tracking (which files loaded when)
    """

    def __init__(self, project_root: Path, duckdb_path: Path):
        """
        Initialize CSV loader

        Args:
            project_root: Path to project root directory
            duckdb_path: Path to DuckDB database file
        """
        self.project_root = project_root
        self.duckdb_path = duckdb_path
        # Files of the current load() that failed to read or insert (a 0-row file is not one)
        self.failed_files: list[dict[str, str]] = []
        self.empty_files: list[str] = []  # new files read with no rows
        self._date_reads: dict[str, str] = {}  # CSV files read with their declared date format
        self._date_converted: dict[str, set[str]] = {}  # file -> columns a declared format reads
        # files that cannot load as they are: dates that do not match the declared format, a
        # reserved column name, a row with more fields than the header
        self._date_failures: dict[str, Exception] = {}
        self._blank_files: set[str] = set()  # CSV files of blank lines only (read as 0 rows)
        self._wide_reads: set[str] = set()  # JSON files read in full to work out column types
        self._padded_reads: set[str] = set()  # CSV files with short rows, read with NULL padding
        self._quoted_reads: dict[str, tuple[str, str]] = {}  # CSV quote and escape seen late
        # CSV files with columns read as text, so that every value stays exactly as written
        self._text_columns: dict[str, set[str]] = {}
        # CSV files with columns read as the DOUBLE / TIMESTAMP that holds every value unchanged
        self._typed_reads: dict[str, dict[str, str]] = {}
        self._kept_types: set[str] = set()  # build columns that keep the live table's type
        self._added_columns: set[str] = set()  # columns --allow-schema-changes added this run
        # text columns whose only odd values make the normal read fail (it names the line)
        self._fails_only: dict[str, set[str]] = {}
        # JSON files read with these columns (every key), some of them as text
        self._json_columns: dict[str, dict[str, str]] = {}
        # declared-date files: the same read with other column types set
        self._date_rereads: dict[str, Callable[[dict[str, str]], DateReading]] = {}
        self.date_warnings: list[str] = []  # ambiguous dates found by the current load()
        self.type_changes: list[str] = []  # live columns whose type the current load() changes
        self.dates_scanned = False  # the current load() looked at a CSV file's dates
        self._unreadable: set[str] = set()  # files pre-validation could not read (left out)
        self._undeleted: set[str] = set()  # names of removed files whose rows could not be removed
        self._delete_problem = ""  # why the last delete failed (fixed wording, no table content)
        self._folder = ""  # the source folder as listed: a file's key is its path below it
        self._record_keys: dict[str, str] = {}  # recorded path -> key, of the current load()
        self._moved_records: list[tuple[str, str]] = []  # (listed path, key) of a record elsewhere
        self._records_seen = 0  # records the last classification read

    def _record_failed_file(
        self, filepath: str, error: BaseException | None, reason: str | None = None
    ) -> None:
        """Remember that *filepath* failed to load, with a short reason holding none of its rows.

        *reason* (fixed Dango wording) is used as given; otherwise it is described from *error*.
        """
        name = os.path.basename(filepath)
        if reason is None:
            reason = describe_file_error(error) if error is not None else "the file failed"
        reason = redacted_error_text(self.project_root, reason)
        reason = " ".join(reason.split())
        if len(reason) > _MAX_REASON_CHARS:
            reason = f"{reason[:_MAX_REASON_CHARS]}..."
        self.failed_files.append({"file": name, "reason": reason})

    @staticmethod
    def _failed_files_error(
        failed: list[dict[str, str]], undeleted_names: Collection[str] = ()
    ) -> str:
        """One line naming the failed files and why (the source's `error` text).

        Files in *undeleted_names* (rows that could not be removed) are named in a sentence of
        their own: they did not fail to load.
        """
        unloaded = [f for f in failed if f["file"] not in undeleted_names]
        undeleted = [f for f in failed if f["file"] in undeleted_names]
        parts = []
        if unloaded:
            parts.append(
                f"{len(unloaded)} file(s) failed to load and were left out: "
                f"{CSVLoader._listed(unloaded)}. Fix or remove the file(s); the next sync tries "
                "them again."
            )
        if undeleted:
            parts.append(
                f"The rows of {len(undeleted)} file(s) no longer picked up could not be removed "
                f"and were kept: {CSVLoader._listed(undeleted)}. The next sync tries again."
            )
        return " ".join(parts)

    @staticmethod
    def _listed(failed: list[dict[str, str]]) -> str:
        """The first failed files with their reasons, and how many more there are."""
        shown = "; ".join(f"{f['file']} ({f['reason']})" for f in failed[:_MAX_LISTED_FAILED_FILES])
        more = len(failed) - _MAX_LISTED_FAILED_FILES
        return shown + (f"; and {more} more" if more > 0 else "")

    def _printable_error(self, error: BaseException) -> str:
        """*error* for ``console.print`` (output is kept in sync logs): no file contents."""
        if isinstance(error, (duckdb.Error, FileReadError)):
            return rich_error_text(self.project_root, describe_file_error(error))
        return rich_error_text(self.project_root, error)

    def _get_read_function(self, filepath: str) -> str:
        """Get DuckDB read function for file format based on extension."""
        ext = Path(filepath).suffix.lower()
        if ext not in SUPPORTED_READ_FUNCTIONS:
            supported = ", ".join(sorted(SUPPORTED_READ_FUNCTIONS.keys()))
            raise ValueError(f"Unsupported file format '{ext}'. Supported extensions: {supported}")
        return SUPPORTED_READ_FUNCTIONS[ext]

    def _read_source(self, filepath: str, types: dict[str, str] | None = None) -> str:
        """The ``FROM`` text that reads a data file.

        CSV files follow the declared date format and read their text columns as text; *types*
        sets the type of more CSV columns. A JSON file is read with its chosen columns, if any.
        """
        wanted = dict(self._typed_reads.get(filepath, {}))
        wanted.update(dict.fromkeys(sorted(self._text_columns.get(filepath, ())), TEXT))
        wanted.update(types or {})
        if filepath in self._date_reads:
            if wanted and filepath in self._date_rereads:
                return self._date_rereads[filepath](wanted).source or self._date_reads[filepath]
            return self._date_reads[filepath]
        read_fn = self._get_read_function(filepath)
        if read_fn == "read_json_auto":
            wanted = self._json_columns.get(filepath, {})
        return read_expression(
            read_fn,
            self._sql_quote(filepath),
            padded=filepath in self._padded_reads,
            wide=filepath in self._wide_reads,
            types=wanted or None,
            quote=self._quoted_reads.get(filepath),
        )

    def _raise_date_failure(self, filepath: str) -> None:
        """Fail a file whose dates do not match the declared format (see ``_prepare_dates``)."""
        failure = self._date_failures.get(filepath)
        if failure is not None:
            raise failure

    def _key(self, filepath: str) -> str:
        """The key of a listed file (``file_keys.file_key``): its path below the source folder."""
        return file_key(filepath, self._folder)

    @staticmethod
    def _sql_quote(value: str) -> str:
        """Escape a string for safe interpolation inside a single-quoted SQL literal.

        Doubles embedded single quotes (DuckDB's own string-literal escaping
        convention) so a filepath or filename containing an apostrophe (e.g. a
        folder named after a client with one in their name) can't break out of
        the quoted literal and malform the query.
        """
        return value.replace("'", "''")

    def load(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Load CSV files incrementally; the DuckDB connection is closed on every exit,
        including an exception (an open handle keeps DuckDB's per-path instance alive)."""
        self._open_conn = None
        try:
            return self._load(*args, **kwargs)
        finally:
            conn, self._open_conn = self._open_conn, None
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # already closed, or nothing left to release
                    pass

    def _load(
        self,
        source_name: str,
        config: CSVSourceConfig,
        target_schema: str = "raw",
        allow_schema_changes: bool = False,
        allow_empty_replace: bool = False,
        table_name: str | None = None,
        record_as: str | None = None,
    ) -> dict[str, Any]:
        """
        Load CSV files incrementally

        Args:
            source_name: Name of the source (used as table prefix)
            config: CSV source configuration
            target_schema: Target schema name (default: 'raw')
            allow_schema_changes: If True, allow schema evolution (add cols, NULL missing)
            allow_empty_replace: If False (default), a sync that would remove every
                existing row (all source files gone, or only 0-row files remain)
                fails with error_type "empty_replace_protection" and changes nothing.
            table_name: Table to load into, in *target_schema* (default: *source_name*).
                A full refresh loads into a separate build table this way.
            record_as: Source name the file records are read and written under (default:
                *source_name*). Every message still names *source_name*.

        Returns:
            Dictionary with load statistics
        """
        console.print(f"📄 Loading file source: {source_name}")
        self.failed_files, self.empty_files, self.date_warnings = [], [], []
        self.type_changes = []
        self.dates_scanned = False
        self._wide_reads, self._padded_reads, self._quoted_reads = set(), set(), {}
        self._text_columns, self._json_columns, self._fails_only = {}, {}, {}
        self._typed_reads = {}
        self._added_columns = set()
        self._unreadable, self._undeleted = set(), set()
        record = record_as or source_name

        # Resolve directory path (relative to project root if not absolute)
        directory = config.directory
        if not directory.is_absolute():
            directory = self.project_root / directory

        if not directory.exists():
            raise FileNotFoundError(f"CSV directory not found: {directory}")
        self._folder = str(directory)

        # Get current files matching pattern
        pattern = str(directory / config.file_pattern)
        listing = list_source_files(directory, config.file_pattern, SUPPORTED_READ_FUNCTIONS)
        current_files = listing.files
        for note in listing.notes:
            console.print(f"  ⚠️  {escape(note)}")
        # Rows are tracked by file name, so same-named files would overwrite each other
        by_name = self._group_by_name(current_files)
        dupes = {n: paths for n, paths in by_name.items() if len(paths) > 1}
        if dupes:
            return self._duplicate_filename_error(directory, dupes)

        # Connect to DuckDB (needed even if no files exist, to process deletions)
        # Lazy import to avoid a circular import: dlt_runner.py imports CSVLoader from this
        # module at its own top level, so a top-level import here would cycle back.
        from dango.ingestion.dlt_runner import _connect_with_lock_retry

        conn = _connect_with_lock_retry(
            self.duckdb_path, source_name, "csv-loader-write", project_root=self.project_root
        )
        self._open_conn = conn

        # Create schema
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {quote_identifier(target_schema)}")

        # Setup metadata tracking
        self._setup_metadata_table(conn)

        # A previously loaded file that still exists in the source's folder (but no longer
        # matches, or is a link that cannot be followed: its rows stay) and shares a name with a
        # current file is the same ambiguity; a gone file is a normal delete. So is a recorded
        # file outside the folder (a copied project's records name the original's files, or the
        # folder setting changed): no listing of this source picks it up again, so the current
        # file of its name replaces its rows like a moved file (`replaces` below).
        prev_loaded = conn.execute(
            "SELECT file_path, file_key FROM _dango_file_metadata "
            "WHERE source_name = ? AND status IN ('loaded', 'updated')",
            [record],
        ).fetchall()
        current_set = set(current_files)
        current_keys = {self._key(f) for f in current_files}
        loaded_paths = {r[0] for r in prev_loaded}
        # A link that cannot be followed is named in the result (a full refresh must not swap
        # it away); a lock file is only noted. Its own rows (by its key) stay.
        loaded_keys = {key or self._key(path) for path, key in prev_loaded}
        for left_out, why in listing.failed.items():
            kept_rows = "; its earlier rows were kept" if self._key(left_out) in loaded_keys else ""
            self._record_failed_file(left_out, None, reason=f"skipped: {why}{kept_rows}")
        for old_path, _key in prev_loaded:
            if (
                old_path not in current_set
                and self._key(old_path) not in current_keys
                and _inside(old_path, directory)
                and os.path.lexists(old_path)
            ):
                clash = by_name.get(os.path.basename(old_path))
                # a case-only rename of a folder (macOS, Windows): the old spelling is this file
                if clash and not _same_file(old_path, clash[0]):
                    conn.close()
                    return self._duplicate_filename_error(
                        directory, {os.path.basename(old_path): [old_path, *clash]}
                    )

        # Show file count
        if not current_files:
            console.print(f"  ⚠️  No files found matching: {pattern}")
        else:
            console.print(f"  Found {len(current_files)} file(s)")

        classified = self._classify_listed(conn, record, current_files, listing, by_name)

        # Target table name
        # Use source_name as the table name within raw_{source_name} schema
        # This follows industry practice (Fivetran, Airbyte) where table name = resource name
        # Result: raw_test_csv_1.test_csv_1 (redundant but clear when schema not shown)
        table_name = table_name or source_name
        target_table = f"{quote_identifier(target_schema)}.{quote_identifier(table_name)}"
        table_exists = self._check_table_exists(conn, target_schema, table_name)

        # A plain sync trusts the records (an unchanged file is skipped): refused before any write
        # when the live table's rows do not match them (a full refresh builds a new table)
        if record == source_name and table_name == source_name:
            # gone names (no listed, kept or duplicate path has them) are deleted and retired anyway
            on_disk = {os.path.basename(p) for p in [*current_files, *listing.kept]}
            on_disk.update(os.path.basename(p) for p in listing.duplicates)
            gone = [f for f in classified["deleted"] if os.path.basename(f) not in on_disk]
            check = partial(
                refusal_before_sync,
                conn,
                self.project_root,
                source_name=source_name,
                target_schema=target_schema,
                table_name=table_name,
                table_exists=table_exists,
                files_left=bool(current_files or listing.kept),
                allow_empty_replace=allow_empty_replace,
                gone=gone,
            )
            # rows and records written before 1.0.15 (or by 1.0.14) get their file's key, proven,
            # once their rows match the records by file name
            if fill_needed(conn, source_name, target_schema, table_name, table_exists):
                refused = check(by_key=False)
                if refused is not None:
                    return refused
                place = FillPlace(
                    folder=self._folder,
                    setting=config.directory,
                    listed={f: self._key(f) for f in current_files},
                    present=partial(
                        _still_there, set(current_files), listing, directory, config.directory
                    ),
                    gone=gone,
                )
                try:
                    filled = fill_file_keys(
                        conn,
                        source_name=source_name,
                        schema=target_schema,
                        table=table_name,
                        table_exists=table_exists,
                        place=place,
                    )
                except BaseException:
                    conn.close()
                    raise
                if filled.refusal is not None:
                    return filled.refusal
                # keys given, records made one (the file of a name's rows loads again)
                classified = self._classify_listed(conn, record, current_files, listing, by_name)
            # the source folder changed: this project's files get the key their path has now
            try:
                rebased = rebase_keys(
                    conn,
                    source_name=source_name,
                    schema=target_schema,
                    table=table_name,
                    table_exists=table_exists,
                    folder=self._folder,
                    project_root=str(self.project_root),
                    setting=config.directory,
                )
            except BaseException:
                conn.close()
                raise
            if rebased.refusal is not None:
                return rebased.refusal
            if rebased.keyed:
                classified = self._classify_listed(conn, record, current_files, listing, by_name)
            refused = check(by_key=True)
            if refused is not None:
                return refused

        self._print_classification(current_files, classified)
        self._follow_moved_records(conn, record)

        # Empty-replace protection, before any write: every source file is gone.
        if not allow_empty_replace and not current_files and table_exists:
            blocked = self._empty_replace_block(conn, source_name, target_table, classified)
            if blocked:
                return blocked

        # PRE-VALIDATE: Check ALL file schemas match before loading ANY data
        # This prevents partial data loading when schema mismatches exist
        self._prepare_dates(conn, source_name, config, classified)
        self._prepare_shapes(conn, classified)
        self._prepare_exact_reads(conn, classified, new_table=not table_exists)
        files_to_validate = [
            entry
            for entry in classified["new"] + classified["updated"]
            if entry[0] not in self._date_failures and entry[0] not in self._blank_files
        ]
        # one type per column, chosen before any file loads (a column not in the table yet); a
        # full refresh keeps each live column's type that every new value fits
        live = self._live_types(conn, target_schema, source_name, table_name)
        settled = self._settle_types(
            conn,
            [f for f, _m in files_to_validate],
            target_table if table_exists else None,
            keep=live,
        )
        evolution_columns: dict[str, str] = {}  # new columns to add if evolving
        if files_to_validate:
            try:
                evolution_columns = self._validate_all_files_schema_match(
                    conn,
                    files_to_validate,
                    target_table,
                    source_name,
                    table_exists,
                    allow_schema_changes=allow_schema_changes,
                )
            except CSVSchemaMismatchError as e:
                # Schema validation failed - exit immediately without loading anything
                conn.close()
                console.print()
                console.print(f"[red]{rich_error_text(self.project_root, e)}[/red]")
                console.print()
                return {
                    "status": "error",
                    "error": str(e),
                    "new": 0,
                    "updated": 0,
                    "deleted": 0,
                    "skipped": len(classified["unchanged"]),
                    "total_rows": 0,
                }

        # Apply schema evolution if needed (add new columns before loading)
        evolution_columns = {c: settled.get(c, t) for c, t in evolution_columns.items()}
        if evolution_columns and table_exists:
            self._evolve_table_schema(conn, target_table, evolution_columns)
            self._added_columns = set(evolution_columns)
            console.print(
                f"  [green]Schema evolved: added {len(evolution_columns)} column(s): "
                f"{', '.join(evolution_columns.keys())}[/green]"
            )

        # Note: We don't drop the table when all files are deleted
        # Instead, we let the file deletion logic below handle it by deleting rows
        # This keeps the table schema intact and allows dbt models to run (producing 0 rows)

        if not table_exists and (classified["new"] or classified["updated"]):
            readable = [f for f, _m in classified["new"] + classified["updated"]]
            readable = [f for f in readable if f not in self._date_failures]
            readable = [f for f in readable if f not in self._blank_files]
            readable = [f for f in readable if f not in self._unreadable]
            if readable:
                before = self._snapshot_reads()
                self._create_table_from_file(conn, readable[0], target_table, source_name)
                if before != self._snapshot_reads():
                    # a value past the sample changed how the first file is read: choose again
                    settled = self._settle_types(conn, readable, None, keep=live)
                # still empty: each column takes the type chosen for every file
                self._set_column_types(conn, target_table, settled)
                self.type_changes = self._report_type_changes(
                    conn, target_schema, source_name, table_name, readable
                )

        # Process files
        stats = {
            "new": 0,
            "updated": 0,
            # records the fill made one with a name's live record are not deleted files: their
            # rows are that file's to reload (design amendment 1)
            "deleted": 0,
            "skipped": len(classified["unchanged"]),
            "total_rows": 0,
        }

        try:
            # A moved file (old path gone, same name): its old rows are removed in the same
            # transaction that loads the new copy (`replaces`), so a copy that fails to load
            # leaves them in place. Records already marked deleted are not in "deleted".
            replaces: dict[str, list[str]] = {}
            if table_exists:
                loading = {
                    os.path.basename(f) for f, _m in classified["new"] + classified["updated"]
                }
                failing = {entry["file"] for entry in self.failed_files}
                kept = []
                for f in classified["deleted"]:
                    name = os.path.basename(f)
                    copy = by_name[name][0] if name in loading else None
                    # a copy that cannot be read or already failed keeps the old rows until it
                    # loads; a 0-row copy is a normal delete (the empty-replace block applies);
                    # a gone file whose name only an unchanged file has goes by its own key
                    if (
                        copy is not None
                        and f in loaded_paths
                        and (
                            copy in self._unreadable
                            or copy in self._date_failures
                            or name in failing
                            or self._has_rows(conn, copy)
                        )
                    ):
                        replaces.setdefault(name, []).append(f)
                    else:
                        kept.append(f)
                classified["deleted"] = kept

            ok_paths = {f for f, _m in classified["unchanged"]}

            # Load new files
            for filepath, _metadata in classified["new"]:
                if filepath in self._unreadable:
                    continue
                if self._load_new_file(
                    conn,
                    filepath,
                    target_table,
                    source_name,
                    skip_schema_check=allow_schema_changes and table_exists,
                    record_as=record,
                    replaces=replaces.get(os.path.basename(filepath)),
                ):
                    stats["new"] += 1
                    stats["deleted"] += len(replaces.get(os.path.basename(filepath), []))
                    ok_paths.add(filepath)

            # Reload updated files (a plain sync with live records never gets here without a table)
            for filepath, _metadata in classified["updated"]:
                if filepath not in self._unreadable and self._reload_updated_file(
                    conn,
                    filepath,
                    target_table,
                    source_name,
                    skip_schema_check=allow_schema_changes and table_exists,
                    record_as=record,
                    replaces=replaces.get(os.path.basename(filepath)),
                ):
                    stats["updated"] += 1
                    stats["deleted"] += len(replaces.get(os.path.basename(filepath), []))
                    ok_paths.add(filepath)

            # A path that is the same real file as another match is dropped from the table only
            # once the file kept in its place is there (loaded now or already unchanged)
            keeper_of = {self._key(d): k for d, k in listing.duplicates.items()}
            classified["deleted"] = [
                f
                for f in classified["deleted"]
                if self._record_keys[f] not in keeper_of
                or keeper_of[self._record_keys[f]] in ok_paths
            ]

            # Empty-replace protection: loads are done, deletions are the last write.
            if not allow_empty_replace and table_exists and classified["deleted"]:
                blocked = self._empty_replace_block(
                    conn, source_name, target_table, classified, list(evolution_columns)
                )
                if blocked:
                    return blocked

            # Delete removed files (one transaction each); a failed one is named, the load is
            # partial and the next sync tries again. A table missing at the start (none now, or
            # made in this run from this run's files) holds no row of a removed file: only the
            # record is marked, not counted (a same-named file just loaded keeps its rows).
            own_rows = table_exists and self._check_table_exists(conn, target_schema, table_name)
            for filepath in classified["deleted"]:
                if (
                    self._remove_gone_file(
                        conn, filepath, target_table if own_rows else None, record
                    )
                    and own_rows
                ):
                    stats["deleted"] += 1

            # Get final row count (only if table exists)
            table_exists = self._check_table_exists(conn, target_schema, table_name)
            if table_exists:
                stats["total_rows"] = conn.execute(
                    f"SELECT COUNT(*) FROM {target_table}"
                ).fetchone()[0]
            else:
                stats["total_rows"] = 0

            conn.close()

            # BUG-169: If files were classified for loading but none loaded, report error (not for
            # new files read with no rows beside recorded files: nothing failed, the rows are right)
            files_attempted = len(classified["new"]) + len(classified["updated"])
            files_loaded = stats["new"] + stats["updated"]
            only_empty = not self.failed_files and stats["skipped"] > 0
            if (
                files_attempted > 0
                and files_loaded == 0
                and stats["deleted"] == 0
                and not only_empty
            ):
                error_msg = (
                    f"No data loaded from {files_attempted} file(s)"
                    " — all files failed or had 0 rows"
                )
                failed = list(self.failed_files)
                if failed:
                    # name the files: this is every sync after a partial one until it is fixed
                    error_msg = (
                        f"No data loaded from {files_attempted} file(s): "
                        f"{self._failed_files_error(failed, self._undeleted)}"
                    )
                console.print(f"  [red]✗ {escape(error_msg)}[/red]")
                no_data: dict[str, Any] = {"status": "error", "error": error_msg, **stats}
                if failed:
                    no_data["failed_files"] = failed
                elif not stats["skipped"]:
                    # every matched file was read, and none had a row
                    no_data["files_read_empty"] = True
                if self.dates_scanned:
                    no_data["date_warnings"] = list(self.date_warnings)
                return no_data

            console.print(
                f"  ✓ Loaded: {stats['new']} new, {stats['updated']} updated, "
                f"{stats['deleted']} deleted | Total rows: {stats['total_rows']}"
            )

            result: dict[str, Any] = {"status": "success", **stats}
            if self.dates_scanned:
                result["date_warnings"] = list(self.date_warnings)
            if self.empty_files:
                result["empty_files"] = list(self.empty_files)
            if self.type_changes:
                result["type_changes"] = list(self.type_changes)
            if self.failed_files:
                # Some files loaded and stay recorded; the failed ones are tried again next sync
                failed = list(self.failed_files)
                result.update(
                    status="partial",
                    failed_files=failed,
                    error=self._failed_files_error(failed, self._undeleted),
                )
            return result

        except CSVSchemaMismatchError as e:
            # Schema mismatch - fail immediately with clear error
            conn.close()
            console.print()
            console.print(f"[red]{rich_error_text(self.project_root, e)}[/red]")
            console.print()
            return {
                "status": "error",
                "error": str(e),
                **stats,
            }
        except BaseException:
            # An interrupt or unexpected failure: release the warehouse file before it propagates
            conn.close()
            raise

    def _classify_listed(
        self,
        conn: duckdb.DuckDBPyConnection,
        record: str,
        current_files: list[str],
        listing: FileListing,
        by_name: dict[str, list[str]],
    ) -> dict[str, list]:
        """``_classify_files`` for the listing, less the records of files left out of it."""
        classified = self._classify_files(conn, record, current_files)
        # A file left out of the listing keeps the rows it already has (it is not a deleted file)
        left_out_keys = {self._key(p) for p in listing.kept}
        classified["deleted"] = [
            f for f in classified["deleted"] if self._record_keys[f] not in left_out_keys
        ]
        return classified

    def _print_classification(self, current_files: list[str], classified: dict[str, list]) -> None:
        """The file counts, once per sync (the fill and the rebase may classify again)."""
        console.print("[dim]  📊 File classification:[/dim]")
        console.print(f"[dim]     Current files on disk: {len(current_files)}[/dim]")
        console.print(f"[dim]     Files in metadata: {self._records_seen}[/dim]")
        if classified["deleted"]:
            console.print("[yellow]  🗑️  Deleted files detected:[/yellow]")
            for f in classified["deleted"]:
                console.print(f"[yellow]     - {f}[/yellow]")
        console.print(
            f"  New: {len(classified['new'])} | "
            f"Updated: {len(classified['updated'])} | "
            f"Unchanged: {len(classified['unchanged'])} | "
            f"Deleted: {len(classified['deleted'])}"
        )

    def _prepare_dates(
        self,
        conn: duckdb.DuckDBPyConnection,
        source_name: str,
        config: CSVSourceConfig,
        classified: dict[str, list],
    ) -> None:
        """Decide how each CSV file about to load is read, and collect the date warnings.

        With a declared date or timestamp format, the files are read as declared and a file with
        values that do not match is set aside in ``_date_failures`` (it fails when its turn
        comes). Without one nothing about reading changes: ambiguous dates are only reported.
        Anything that goes wrong while looking leaves the file to be read, and fail, as before.
        """
        settings = DateSettings(config.date_format, config.timestamp_format)
        plan = plan_dates(
            conn,
            source_name,
            settings,
            [f for f, _m in classified["new"] + classified["updated"]],
            classified["unchanged"],
        )
        self._date_reads, self._date_failures = plan.reads, plan.failures
        self._date_rereads, self._date_converted = plan.rereads, plan.converted
        self.date_warnings, self.dates_scanned = plan.warnings, plan.scanned
        for message in self.date_warnings:
            console.print(f"  [yellow]⚠️  {escape(message)}[/yellow]")

    def _prepare_shapes(self, conn: duckdb.DuckDBPyConnection, classified: dict[str, list]) -> None:
        """Decide how each CSV file is laid out, and set aside the files that cannot load.

        A CSV file of blank lines only is read as 0 rows (no table is made from it). A CSV file
        whose columns differ when short rows are padded with NULL is read that way. A file with
        a column Dango reserves, or a row with more fields than its header, fails when its turn
        comes, like a file with dates that do not match (``_date_failures``). A file that cannot
        be read here is left to fail, as before, when it is read.
        """
        self._blank_files = set()
        for filepath, _meta in classified["new"] + classified["updated"]:
            if filepath in self._date_failures:
                continue
            if is_blank_file(filepath):
                self._blank_files.add(filepath)
                continue
            try:
                columns = self._get_file_columns(conn, filepath)
                ragged = False
                if filepath.lower().endswith(".csv") and filepath not in self._date_reads:
                    # a row with a different number of fields upsets the delimiter DuckDB finds
                    self._padded_reads.add(filepath)
                    padded = self._get_file_columns(conn, filepath)
                    ragged = padded != columns
                    if not ragged:
                        self._padded_reads.discard(filepath)
                    columns = padded
                    quote = is_big_enough(filepath) and late_quote(
                        conn, self._sql_quote(filepath), padded=ragged
                    )
                    if quote:
                        self._quoted_reads[filepath] = quote
                        columns = self._get_file_columns(conn, filepath)
                problem = shape_problem(
                    filepath,
                    columns,
                    ragged=ragged,
                    holds_value=partial(self._has_value, conn, filepath),
                )
            except Exception as exc:
                reraise_if_interrupt(exc)
                continue
            if problem is not None:
                self._date_failures[filepath] = problem

    def _has_value(self, conn: duckdb.DuckDBPyConnection, filepath: str, column: str) -> bool:
        """True if some row of the file has a value in *column* (an error counts as yes)."""
        try:
            row = conn.execute(
                f"SELECT count({quote_identifier(column)}), count({_ROW}) "
                f"FROM {self._read_source(filepath)} AS {_ROW}"
            ).fetchone()
        except duckdb.Error as exc:
            reraise_if_interrupt(exc)
            return True
        return bool(row and row[0])

    def _prepare_exact_reads(
        self, conn: duckdb.DuckDBPyConnection, classified: dict[str, list], *, new_table: bool
    ) -> None:
        """Read a column as text where DuckDB's own type would change a value of the file.

        A CSV file's columns are checked by ``csv_text_columns`` (DOUBLE columns in every file;
        every typed column in a file big enough to have rows past DuckDB's 20,480-row sample). A
        JSON file with a late value is read in full (``_prepare_json``). A file that cannot be
        looked at is left to be read as it was.
        """
        for filepath, _meta in classified["new"] + classified["updated"]:
            if filepath in self._date_failures or filepath in self._blank_files:
                continue
            read_function = self._get_read_function(filepath)
            try:
                if read_function == "read_json_auto":
                    self._prepare_json(conn, filepath, new_table=new_table)
                elif read_function == "read_csv_auto":
                    types = self._get_file_column_types(conn, filepath)
                    text, fails_only = csv_text_columns(
                        conn,
                        partial(self._read_source, filepath),
                        types,
                        big=is_big_enough(filepath),
                        dates=filepath not in self._date_reads,
                    )
                    # DuckDB's own date/time reads (a declared format reads only the columns it
                    # converts: an ISO column under a local-layout format is DuckDB's)
                    own = self._date_converted.get(filepath, set())
                    times = {
                        column: kind
                        for column, kind in types.items()
                        if kind in TIME_KINDS and column not in own and column not in text
                    }
                    if times:
                        text |= self._changed_times(conn, filepath, types, times)
                    if text:
                        self._text_columns[filepath] = text
                        self._fails_only[filepath] = fails_only
            except Exception as exc:
                reraise_if_interrupt(exc)
                continue

    def _changed_times(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        types: dict[str, str],
        times: dict[str, str],
    ) -> set[str]:
        """The columns of *times* (DATE, TIMESTAMP or TIME, read by DuckDB's own parser) holding a
        value that read changes, such as an invalid time it drops from a date; none if the file
        cannot be read (its load then fails by name)."""
        try:
            return changed_dates_and_times(
                conn, self._read_source(filepath, dict.fromkeys(types, TEXT)), times
            )
        except duckdb.Error as exc:
            reraise_if_interrupt(exc)
            return set()

    def _prepare_json(
        self, conn: duckdb.DuckDBPyConnection, filepath: str, *, new_table: bool
    ) -> None:
        """Read a JSON file in full when a late value needs it, and a DOUBLE column as text when
        it holds a whole number above 2^53 (every key is listed, so none is dropped).

        For a table made in this run, a big file is first read once as it is: a late value that
        does not fit (text in a number column, a list, a new key) fails that read, and the file
        is read in full from the start, so the types chosen for the table are the ones it loads
        with. Against an existing table such a file is read in full only when its load fails, and
        fails by name if it then does not fit, as before.
        """
        quoted = self._sql_quote(filepath)
        big = is_big_enough(filepath)
        if big and new_table:
            try:
                conn.execute(
                    f"SELECT count({_ROW}) FROM {self._read_source(filepath)} AS {_ROW}"
                ).fetchone()
            except duckdb.Error as exc:
                reraise_if_interrupt(exc)
                if not can_read_wider(filepath, exc):
                    raise
                self._wide_reads.add(filepath)
        if (
            big
            and filepath not in self._wide_reads
            and json_has_late_value(conn, quoted, self._get_file_column_types(conn, filepath))
        ):
            self._wide_reads.add(filepath)  # explicit columns would drop a key first seen late
        types = self._get_file_column_types(conn, filepath)
        text = json_text_columns(conn, quoted, types)
        if not text:
            return
        if big and filepath not in self._wide_reads:
            self._wide_reads.add(filepath)  # the keys of every row, not only of the sample
            types = self._get_file_column_types(conn, filepath)
        if types:
            self._json_columns[filepath] = {**types, **dict.fromkeys(text, TEXT)}

    def _snapshot_reads(self) -> tuple[frozenset[str], tuple[tuple[str, frozenset[str]], ...], str]:
        """What decides how files are read (full JSON reads, text and typed columns)."""
        text = tuple(sorted((f, frozenset(c)) for f, c in self._text_columns.items()))
        return (
            frozenset(self._wide_reads),
            text,
            repr(sorted((f, sorted(c.items())) for f, c in self._typed_reads.items())),
        )

    def _is_csv(self, filepath: str) -> bool:
        return self._get_read_function(filepath) == "read_csv_auto"

    def _settle_types(
        self,
        conn: duckdb.DuckDBPyConnection,
        files: list[str],
        target_table: str | None,
        keep: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Choose one type for each column not in the table yet; return ``{column: type}``.

        *target_table* is None when this run makes the table: every column is chosen. Each file
        that holds a value in the column votes with the type it reads it as (``settled_type``):
        when CSV files disagree, the column is text and every CSV file reads it as text, unless
        every value of every file fits a DOUBLE or TIMESTAMP unchanged (``lossless_type``, also
        for a column Dango reads as text because of a value past DuckDB's sample). A column the
        table already holds as text is read as text from every CSV file. A column the table
        holds with another type keeps the file's normal read when its only odd values are ones
        that make that read fail by name; a file's text column whose values all fit the table's
        DOUBLE or TIMESTAMP unchanged is read as that type. *keep* (a full refresh: the live
        table's types) gives a new column the live type when every value fits it unchanged
        (``_fits_type``); otherwise the type chosen here stays and the change is reported.
        Nothing is loaded.
        """
        table_types = self._get_table_column_types(conn, target_table) if target_table else {}
        types_of = {f: self._read_types(conn, f) for f in files}
        settled: dict[str, str] = {}
        candidates: dict[str, list[str]] = {}  # columns that may take a type every value fits
        later: dict[str, list[str]] = {}  # table columns some files read as text
        for column in dict.fromkeys(c for f in files for c in types_of[f]):
            holders = [f for f in files if column in types_of[f]]
            if column in table_types:
                if table_types[column] == TEXT:
                    self._read_as_text(column, holders, types_of)
                    continue
                for filepath in holders:
                    if column in self._fails_only.get(filepath, ()):
                        # the normal read fails on that value and names its line, as before
                        self._text_columns[filepath].discard(column)
                if table_types[column] in FITS:
                    later[column] = [f for f in holders if self._is_text_read(f, column)]
                continue
            votes = [(f, types_of[f][column]) for f in holders]
            if len({kind for _f, kind in votes}) > 1:
                votes = [(f, kind) for f, kind in votes if self._votes(conn, f, column, kind)]
            kind, text = settled_type(conn, [(k, self._is_csv(f)) for f, k in votes])
            if text:
                self._read_as_text(column, holders, types_of)
            if kind is not None:
                settled[column] = kind
            if all(self._may_check(f) for f in holders) and (
                text or any(self._is_text_read(f, column) for f in holders)
            ):
                candidates[column] = holders
        shapes = self._value_shapes(conn, {**candidates, **later})
        for column, holders in candidates.items():
            kind = lossless_type([shapes.get((f, column)) for f in holders])
            if kind is not None:
                self._read_with_type(column, holders, kind)
                settled[column] = kind
        for column, holders in later.items():
            for filepath in holders:
                if lossless_type([shapes.get((filepath, column))]) in FITS[table_types[column]]:
                    self._read_with_type(column, [filepath], table_types[column])
        self._kept_types = set()
        for column, kind in (keep or {}).items():
            holders = [f for f in files if column in types_of[f]]
            if column in table_types or not holders or settled.get(column) == kind:
                continue
            if self._fits_type(conn, column, holders, kind):
                settled[column] = kind
                self._kept_types.add(column)
        return settled

    def _live_types(
        self, conn: duckdb.DuckDBPyConnection, schema: str, source_name: str, table_name: str
    ) -> dict[str, str]:
        """The live table's column types when this load builds another table (a full refresh)."""
        if table_name == source_name or not self._check_table_exists(conn, schema, source_name):
            return {}
        live = f"{quote_identifier(schema)}.{quote_identifier(source_name)}"
        return self._get_table_column_types(conn, live)

    def _fits_type(
        self, conn: duckdb.DuckDBPyConnection, column: str, files: list[str], kind: str
    ) -> bool:
        """True when every value of *column* in *files* is unchanged as *kind* (cast and back).

        Text: a CSV file reads the column as text, exactly as written (set here when it fits).
        """
        checked = [f for f in files if kind != TEXT or not self._is_csv(f)]
        for filepath in checked:
            now = self._read_types(conn, filepath).get(column)
            if now is None:
                return False
            if now == kind:
                continue
            try:
                verdict = self._column_verdict(conn, filepath, quote_identifier(column), kind, now)
            except duckdb.Error as exc:
                reraise_if_interrupt(exc)
                return False
            if verdict:
                return False
        if kind == TEXT:
            for filepath in files:
                if self._is_csv(filepath):
                    self._text_columns.setdefault(filepath, set()).add(column)
        return True

    def _may_check(self, filepath: str) -> bool:
        """A CSV file read without a declared date format (its values can be checked as text)."""
        return self._is_csv(filepath) and filepath not in self._date_reads

    def _is_text_read(self, filepath: str, column: str) -> bool:
        """True when Dango reads *column* of the file as text (DuckDB's own type would change)."""
        return self._may_check(filepath) and column in self._text_columns.get(filepath, ())

    def _value_shapes(
        self, conn: duckdb.DuckDBPyConnection, wanted: dict[str, list[str]]
    ) -> dict[tuple[str, str], Shape]:
        """``value_shapes`` of each file's columns in *wanted* (one read per file); a file that
        cannot be read is left out, so its columns keep the reads they have."""
        by_file: dict[str, list[str]] = {}
        for column, files in wanted.items():
            for filepath in files:
                by_file.setdefault(filepath, []).append(column)
        shapes: dict[tuple[str, str], Shape] = {}
        for filepath, columns in by_file.items():
            source = self._read_source(filepath, dict.fromkeys(columns, TEXT))
            try:
                found = value_shapes(conn, source, columns)
            except duckdb.Error as exc:
                reraise_if_interrupt(exc)
                continue
            shapes.update(((filepath, column), shape) for column, shape in found.items())
        return shapes

    def _read_with_type(self, column: str, files: list[str], kind: str) -> None:
        """Read *column* of each CSV file as *kind* (every value was checked to fit it)."""
        for filepath in files:
            self._text_columns.get(filepath, set()).discard(column)
            self._fails_only.get(filepath, set()).discard(column)
            self._typed_reads.setdefault(filepath, {})[column] = kind

    def _read_types(self, conn: duckdb.DuckDBPyConnection, filepath: str) -> dict[str, str]:
        """A file's column types, read without writing anything; {} if it cannot be read.

        A file that cannot be read has no say in the types, and fails by name when it loads. A
        file whose column names hold control characters is not text: it is left out of the load
        (``_get_file_columns``), so it has no say either.
        """
        try:
            rows = conn.execute(
                f"DESCRIBE SELECT * FROM {self._read_source(filepath)} LIMIT 0"
            ).fetchall()
        except duckdb.Error as exc:
            reraise_if_interrupt(exc)
            return {}
        if any(_has_control_character(row[0]) for row in rows):
            return {}
        return {row[0]: row[1] for row in rows}

    def _votes(
        self, conn: duckdb.DuckDBPyConnection, filepath: str, column: str, kind: str
    ) -> bool:
        """False for a column DuckDB typed as text only because it holds no value in the file."""
        if kind not in (TEXT, "JSON") or column in self._text_columns.get(filepath, ()):
            return True
        return self._has_value(conn, filepath, column)

    def _read_as_text(
        self, column: str, files: list[str], types_of: dict[str, dict[str, str]]
    ) -> None:
        """Read *column* as text, exactly as written, from each CSV file of *files*."""
        for filepath in files:
            if self._is_csv(filepath) and types_of[filepath].get(column) != TEXT:
                self._text_columns.setdefault(filepath, set()).add(column)

    def _set_column_types(
        self, conn: duckdb.DuckDBPyConnection, target_table: str, settled: dict[str, str]
    ) -> None:
        """Give the EMPTY table made in this run the chosen type of each column.

        An error is not caught: a table left with another type than the one chosen would load
        the files differently, so the load fails instead (a full refresh keeps the old table).
        """
        current = self._get_table_column_types(conn, target_table)
        for column, kind in settled.items():
            if column not in current or current[column] == kind:
                continue
            conn.execute(
                f"ALTER TABLE {target_table} ALTER COLUMN {quote_identifier(column)} "
                f"SET DATA TYPE {kind}"
            )

    def _has_rows(self, conn: duckdb.DuckDBPyConnection, filepath: str) -> bool:
        """True if the file reads cleanly and has at least one row."""
        if is_blank_file(filepath):
            return False
        try:
            source = self._read_source(filepath)
            return bool(conn.execute(f"SELECT COUNT(*) FROM {source}").fetchone()[0])
        except Exception:
            reraise_current_if_interrupt()
            return False

    @staticmethod
    def _group_by_name(files: list[str]) -> dict[str, list[str]]:
        by_name: dict[str, list[str]] = defaultdict(list)
        for f in files:
            by_name[os.path.basename(f)].append(f)
        return by_name

    @staticmethod
    def _duplicate_filename_error(directory: Path, dupes: dict[str, list[str]]) -> dict[str, Any]:
        """Refuse the sync: files sharing a name cannot be told apart in the table."""

        def _rel(f: str) -> str:
            try:
                return str(Path(f).relative_to(directory))
            except ValueError:
                return f

        shown = [
            f"{name} ({', '.join(_rel(p) for p in paths)})"
            for name, paths in list(dupes.items())[:3]
        ]
        msg = (
            f"Multiple files share the same file name: {'; '.join(shown)}. "
            "Files matched by a local_files source must have unique file names (rows are "
            "tracked by file name). Rename the files (for example `2026-09-sales.csv`) or "
            "narrow `file_pattern` so each name matches once (a file that was loaded earlier and "
            "still exists on disk also counts: rename or remove it). Nothing was changed."
        )
        console.print(f"  [red]❌ {msg}[/red]")
        return {
            "status": "failed",
            "error": msg,
            "error_type": DUPLICATE_FILENAME_ERROR_TYPE,
            "new": 0,
            "updated": 0,
            "deleted": 0,
            "skipped": 0,
            "total_rows": 0,
        }

    def _empty_replace_block(
        self,
        conn: duckdb.DuckDBPyConnection,
        source_name: str,
        target_table: str,
        classified: dict[str, list],
        undo_columns: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """Return a failed result (closing conn) if deleting the removed files'
        rows would leave the table empty; None if the sync may proceed."""
        if not classified["deleted"]:
            return None
        keys = [self._record_keys.get(f) or self._key(f) for f in classified["deleted"]]
        marks = ", ".join("?" for _ in keys)
        total = conn.execute(f"SELECT COUNT(*) FROM {target_table}").fetchone()[0]
        doomed = conn.execute(
            f"SELECT COUNT(*) FROM {target_table} WHERE _dango_file_path IN ({marks})", keys
        ).fetchone()[0]
        if total == 0 or doomed != total:
            return None
        # Undo this run's schema evolution so the block leaves the table untouched
        for col in undo_columns or []:
            conn.execute(
                f"ALTER TABLE {target_table} DROP COLUMN IF EXISTS {quote_identifier(col)}"
            )
        conn.close()
        from dango.ingestion.dlt_runner import EMPTY_REPLACE_PROTECTION_ERROR_TYPE

        error_msg = (
            f"All source files are missing or empty — existing {total:,} rows "
            f"preserved. To force sync with empty data, use: "
            f"dango sync {source_name} --allow-empty-replace"
        )
        console.print(f"  [red]❌ {error_msg}[/red]")
        return {
            "status": "failed",
            "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
            "error": error_msg,
            "new": 0,
            "updated": 0,
            "deleted": 0,
            "skipped": len(classified["unchanged"]),
            "total_rows": total,
        }

    def _setup_metadata_table(self, conn: duckdb.DuckDBPyConnection) -> None:
        """Create metadata tracking table if not exists"""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS _dango_file_metadata (
                source_name VARCHAR,
                file_path VARCHAR,
                file_size BIGINT,
                file_mtime TIMESTAMP,
                rows_loaded BIGINT,
                status VARCHAR,
                loaded_at TIMESTAMP,
                error_message VARCHAR,
                file_key VARCHAR,
                PRIMARY KEY (source_name, file_path)
            )
        """)
        # records made before 1.0.15: the key is filled by ``file_keys.fill_file_keys()``
        conn.execute("ALTER TABLE _dango_file_metadata ADD COLUMN IF NOT EXISTS file_key VARCHAR")

    def _get_file_metadata(self, filepath: str) -> dict[str, Any]:
        """Get file size and modification time"""
        stat = os.stat(filepath)
        return {"size": stat.st_size, "mtime": datetime.fromtimestamp(stat.st_mtime)}

    def _classify_files(
        self, conn: duckdb.DuckDBPyConnection, source_name: str, current_files: list[str]
    ) -> dict[str, list]:
        """Classify files into: new, updated, unchanged, deleted (by key: ``file_keys.py``).

        "deleted" lists the paths of live records whose key no listed file has. An unchanged file
        whose record names another path (the project was copied or moved) is noted in
        ``_moved_records`` so its record follows it.
        """
        result = conn.execute(
            """
            SELECT file_path, file_mtime, status, file_size, file_key
            FROM _dango_file_metadata
            WHERE source_name = ?
            ORDER BY status = 'deleted', file_path
        """,
            [source_name],
        ).fetchall()

        # Files whose rows were removed (status 'deleted') count as not loaded,
        # so the same file returning (e.g. moved back, mtime unchanged) reloads.
        self._record_keys = {}
        by_key: dict[str, tuple[str, datetime, int | None, str | None]] = {}
        for file_path, mtime, status, size, key in result:
            key = key or self._key(file_path)
            self._record_keys[file_path] = key
            by_key.setdefault(key, (file_path, mtime, size, status))  # a live record first

        new_files = []
        updated_files = []
        unchanged_files = []
        self._moved_records = []
        for filepath in current_files:
            metadata = self._get_file_metadata(filepath)
            known = by_key.get(self._key(filepath))
            if known is None or known[3] == "deleted":
                new_files.append((filepath, metadata))
            elif _file_changed(metadata, known[1], known[2]):
                updated_files.append((filepath, metadata))
            else:
                unchanged_files.append((filepath, metadata))
                if known[0] != filepath:
                    self._moved_records.append((filepath, self._key(filepath)))

        # Find deleted files: a record already marked deleted owns no rows and deletes none again
        current_keys = {self._key(f) for f in current_files}
        deleted_files = [
            path
            for key, (path, _m, _s, status) in by_key.items()
            if key not in current_keys and status != "deleted"
        ]

        self._records_seen = len(result)  # printed once by _print_classification
        return {
            "new": new_files,
            "updated": updated_files,
            "unchanged": unchanged_files,
            "deleted": deleted_files,
        }

    def _follow_moved_records(self, conn: duckdb.DuckDBPyConnection, record: str) -> None:
        """Point the records of unchanged files at the paths they are listed at now (a copied or
        moved project), in one transaction. Only the path changes: the key, and so the rows, stay.
        A failure keeps the old paths, which is harmless (a later sync tries again)."""
        if not self._moved_records:
            return
        try:
            conn.execute("BEGIN TRANSACTION")
            for filepath, key in self._moved_records:
                # a deleted record at the new path owns no rows; a live one there is left alone
                conn.execute(
                    "DELETE FROM _dango_file_metadata WHERE source_name = ? AND file_path = ? "
                    "AND status = 'deleted'",
                    [record, filepath],
                )
                taken = conn.execute(
                    "SELECT COUNT(*) FROM _dango_file_metadata WHERE source_name = ? "
                    "AND file_path = ?",
                    [record, filepath],
                ).fetchone()[0]
                if not taken:
                    conn.execute(
                        "UPDATE _dango_file_metadata SET file_path = ? WHERE source_name = ? "
                        "AND file_key = ? AND status IS DISTINCT FROM 'deleted'",
                        [filepath, record, key],
                    )
            conn.execute("COMMIT")
        except Exception as error:
            reraise_if_interrupt(error)
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            console.print(
                "  ⚠️  Could not point the file records at the files' new place "
                f"({type(error).__name__}); the next sync tries again"
            )
        except BaseException:
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            raise

    def _check_table_exists(self, conn: duckdb.DuckDBPyConnection, schema: str, table: str) -> bool:
        """Check if table exists (in any letter case: DuckDB names ignore case)"""
        result = conn.execute(
            """
            SELECT COUNT(*) FROM information_schema.tables
            WHERE lower(table_schema) = lower(?) AND lower(table_name) = lower(?)
        """,
            [schema, table],
        ).fetchone()[0]
        return result > 0

    def _get_file_columns(self, conn: duckdb.DuckDBPyConnection, filepath: str) -> list[str]:
        """
        Get column names from a data file (CSV, JSON, JSONL, or Parquet).

        Args:
            conn: DuckDB connection
            filepath: Path to data file

        Returns:
            List of column names (excluding metadata columns)
        """
        temp_view = f"_temp_schema_check_{int(datetime.now().timestamp())}"
        try:
            conn.execute(
                f"CREATE TEMP VIEW {temp_view} AS "
                f"SELECT * FROM {self._read_source(filepath)} LIMIT 0"
            )
            columns = [col[0] for col in conn.execute(f"DESCRIBE {temp_view}").fetchall()]
            conn.execute(f"DROP VIEW {temp_view}")
            if any(_has_control_character(col) for col in columns):
                raise OSError(0, _NOT_TEXT_REASON)
            return columns
        except Exception as e:
            reraise_if_interrupt(e)
            # Clean up view if it exists
            try:
                conn.execute(f"DROP VIEW IF EXISTS {temp_view}")
            except Exception:  # noqa: BLE001
                pass
            # `from None`: DuckDB's message quotes the file's rows
            raise FileReadError(f"Failed to read file schema from {filepath}", e) from None

    def _get_table_columns(self, conn: duckdb.DuckDBPyConnection, table_name: str) -> list[str]:
        """
        Get column names from an existing table (excluding metadata columns).

        Args:
            conn: DuckDB connection
            table_name: Fully qualified table name (schema.table)

        Returns:
            List of data column names (excludes _dango_* columns)
        """
        return list(self._get_table_column_types(conn, table_name))

    def _get_table_column_types(
        self, conn: duckdb.DuckDBPyConnection, table_name: str
    ) -> dict[str, str]:
        """Get column names and types from an existing table (excluding metadata columns).

        Args:
            conn: DuckDB connection
            table_name: Fully qualified table name (schema.table)

        Returns:
            Mapping of {column_name: data_type}, excludes _dango_* columns
        """
        return {
            row[0]: row[1]
            for row in conn.execute(f"DESCRIBE {table_name}").fetchall()
            if not row[0].startswith("_dango_")
        }

    def _get_file_column_types(
        self, conn: duckdb.DuckDBPyConnection, filepath: str
    ) -> dict[str, str]:
        """Get column names and types from a data file.

        Args:
            conn: DuckDB connection
            filepath: Path to data file

        Returns:
            Mapping of {column_name: data_type}
        """
        temp_view = f"_temp_types_check_{int(datetime.now().timestamp())}"
        try:
            conn.execute(
                f"CREATE TEMP VIEW {temp_view} AS "
                f"SELECT * FROM {self._read_source(filepath)} LIMIT 0"
            )
            rows = conn.execute(f"DESCRIBE {temp_view}").fetchall()
            conn.execute(f"DROP VIEW {temp_view}")
            return {row[0]: row[1] for row in rows}
        except Exception as exc:
            reraise_if_interrupt(exc)
            try:
                conn.execute(f"DROP VIEW IF EXISTS {temp_view}")
            except Exception:  # noqa: BLE001
                pass
            return {}

    def _evolve_table_schema(
        self,
        conn: duckdb.DuckDBPyConnection,
        target_table: str,
        new_columns: dict[str, str],
    ) -> None:
        """Add new columns to an existing table for schema evolution.

        Args:
            conn: DuckDB connection
            target_table: Fully qualified table name (schema.table)
            new_columns: Mapping of {column_name: column_type} to add.
                Both col_name and col_type come from DuckDB's DESCRIBE output
                (inferred from the data file), not from raw user input.
        """
        for col_name, col_type in new_columns.items():
            conn.execute(
                f"ALTER TABLE {target_table} ADD COLUMN {quote_identifier(col_name)} {col_type}"
            )

    def _build_insert_select(
        self,
        conn: duckdb.DuckDBPyConnection,
        temp_table: str,
        target_table: str,
    ) -> tuple[str, list[str]]:
        """Build INSERT SELECT with NULL padding for missing columns.

        Returns:
            Tuple of (sql_statement, missing_data_columns). missing_data_columns lists
            non-metadata columns present in target but absent from temp (will be NULL).
        """
        target_cols = [row[0] for row in conn.execute(f"DESCRIBE {target_table}").fetchall()]
        temp_cols = {row[0] for row in conn.execute(f"DESCRIBE {temp_table}").fetchall()}

        select_parts = []
        missing_data_cols = []
        for col in target_cols:
            if col in temp_cols:
                select_parts.append(quote_identifier(col))
            else:
                select_parts.append(f"NULL AS {quote_identifier(col)}")
                if not col.startswith("_dango_"):
                    missing_data_cols.append(col)

        select_clause = ", ".join(select_parts)
        sql = f"INSERT INTO {target_table} SELECT {select_clause} FROM {temp_table}"
        return sql, missing_data_cols

    def _validate_all_files_schema_match(
        self,
        conn: duckdb.DuckDBPyConnection,
        files: list[tuple],  # List of (filepath, metadata) tuples
        target_table: str,
        source_name: str,
        table_exists: bool,
        allow_schema_changes: bool = False,
    ) -> dict[str, str]:
        """
        Pre-validate ALL CSV files have matching schemas before loading ANY data.

        For first load (no table): Validates all files have identical schemas.
        For incremental (table exists): Validates all files match existing table schema.

        When ``allow_schema_changes=True`` and table exists, extra columns in files
        are collected for ALTER TABLE, and missing columns are allowed (NULLs).

        Args:
            conn: DuckDB connection
            files: List of (filepath, metadata) tuples to validate
            target_table: Target table name (schema.table)
            source_name: Source name (for error messages)
            table_exists: Whether target table already exists
            allow_schema_changes: If True, tolerate schema differences

        Returns:
            Dict of {column_name: column_type} for new columns to add (empty if none).

        Raises:
            CSVSchemaMismatchError: If any schema mismatch is found (strict mode)
        """
        if not files:
            return {}

        # Extract just file paths
        filepaths = [f[0] for f in files]

        # Get schema from first file (or existing table)
        reference_file: str | None = None
        if table_exists:
            # Incremental load: all files must match existing table
            reference_columns = self._get_table_columns(conn, target_table)
            reference_name = "existing table"
        else:
            # First load: all files must match the first file that can be read
            reference_columns = []
            for candidate in filepaths:
                try:
                    reference_columns = self._get_file_columns(conn, candidate)
                except FileReadError as unreadable:
                    self._leave_out_unreadable(candidate, unreadable)
                    continue
                reference_file = candidate
                break
            if reference_file is None:
                return {}
            reference_name = os.path.basename(reference_file)

        reference_set = set(reference_columns)

        # Validate each file against reference schema
        mismatched_files = []
        # Track all new columns across files (for schema evolution)
        all_new_columns: dict[str, str] = {}

        for filepath in filepaths:
            filename = os.path.basename(filepath)

            # Skip the reference file for first load, and files already found unreadable
            if filepath in self._unreadable or (not table_exists and filepath == reference_file):
                continue

            try:
                file_columns = self._get_file_columns(conn, filepath)
                file_set = set(file_columns)

                if file_set != reference_set:
                    new_columns = file_set - reference_set
                    missing_columns = reference_set - file_set

                    if allow_schema_changes and table_exists:
                        # Collect new columns with their types for evolution
                        if new_columns:
                            file_types = self._get_file_column_types(conn, filepath)
                            for col in new_columns:
                                if col in file_types:
                                    all_new_columns.setdefault(col, file_types[col])
                        # Missing columns are allowed (will be NULL)
                        # Don't add to mismatched_files
                    else:
                        mismatched_files.append(
                            {
                                "filename": filename,
                                "columns": file_columns,
                                "new_columns": new_columns,
                                "missing_columns": missing_columns,
                            }
                        )

                if allow_schema_changes and table_exists:
                    # Whether names matched exactly or evolved above, columns common to
                    # both file and table still need type verification — this is the
                    # ONLY validation path reached when allow_schema_changes=True, since
                    # _load_new_file/_reload_updated_file skip _validate_schema_match
                    # entirely (skip_schema_check=allow_schema_changes) on this path.
                    self._check_column_types(conn, filepath, target_table, source_name)
            except FileReadError as unreadable:
                # One unreadable file leaves only itself out; the others load
                self._leave_out_unreadable(filepath, unreadable)
            except Exception as e:
                reraise_if_interrupt(e)
                shown = str(e) if isinstance(e, CSVSchemaMismatchError) else describe_file_error(e)
                mismatched_files.append({"filename": filename, "error": shown})

        # If any mismatches found, build detailed error message
        if mismatched_files:
            error_lines = ["❌ Schema validation failed", "", f"{'=' * 60}", ""]

            if table_exists:
                error_lines.append("Validating files against existing table schema:")
            else:
                error_lines.append(f"Validating {len(filepaths)} file(s) for consistent schema:")

            error_lines.append("")

            # Show reference schema
            error_lines.append(f"Reference schema ({reference_name}):")
            error_lines.append(f"  {sorted(reference_columns)}")
            error_lines.append("")

            # Show mismatched files
            error_lines.append(f"Files with schema mismatches ({len(mismatched_files)}):")
            error_lines.append("")

            for mismatch in mismatched_files:
                if "error" in mismatch:
                    error_lines.append(f"  ✗ {mismatch['filename']}")
                    error_lines.append(f"    Error reading file: {mismatch['error']}")
                else:
                    error_lines.append(f"  ✗ {mismatch['filename']}")
                    if mismatch["new_columns"]:
                        error_lines.append(f"    Extra columns: {sorted(mismatch['new_columns'])}")
                    if mismatch["missing_columns"]:
                        error_lines.append(
                            f"    Missing columns: {sorted(mismatch['missing_columns'])}"
                        )
                error_lines.append("")

            error_lines.extend(
                [
                    f"{'=' * 60}",
                    "",
                    "❌ No data was loaded",
                    "",
                    "To fix:",
                    "  1. Ensure all data files have identical schemas",
                    "  2. OR remove/fix mismatched files",
                    "  3. dango sync",
                    "",
                ]
            )

            if table_exists:
                error_lines.extend(
                    [
                        "If you need to change the table schema:",
                        *self._schema_fix_instructions(source_name),
                        "",
                        "Or use --allow-schema-changes to accept schema evolution.",
                    ]
                )

            raise CSVSchemaMismatchError("\n".join(error_lines))

        return all_new_columns

    def _leave_out_unreadable(self, filepath: str, error: FileReadError) -> None:
        """Record a file whose columns cannot be read as failed and keep it out of this load."""
        console.print(
            f"    ❌ Failed to read {os.path.basename(filepath)}: {self._printable_error(error)}"
        )
        self._unreadable.add(filepath)
        self._record_failed_file(filepath, error)

    @staticmethod
    def _schema_fix_instructions(source_name: str) -> list[str]:
        """Standard 4-step recovery instructions shown in every schema-mismatch error.

        Args:
            source_name: Source name (for the remove/re-add commands)

        Returns:
            Lines of the "remove -> clean -> re-add -> sync" recovery flow
        """
        return [
            f"  1. dango source remove {source_name}",
            "  2. dango db clean",
            f"  3. dango source add  # Re-add '{source_name}'",
            "  4. dango sync",
        ]

    def _check_column_types(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        target_table: str,
        source_name: str,
        only: set[str] | None = None,
    ) -> None:
        """Check a file's column types against an existing table's locked-in types.

        *only*: check just these columns (the ones ``--allow-schema-changes`` added in this run).

        Raises CSVSchemaMismatchError if any column's data can't be cast to the
        table's type. Only checks columns present in BOTH the file and the table —
        a column entirely absent from the file (allowed under schema evolution,
        NULL-padded elsewhere) is not a type mismatch and is silently skipped here;
        callers that need to reject missing/extra columns must check names separately.

        Args:
            conn: DuckDB connection
            filepath: Path to CSV file to validate
            target_table: Target table name (schema.table)
            source_name: Source name (for error messages)

        Raises:
            CSVSchemaMismatchError: If a type mismatch is found or can't be ruled out
        """
        table_types = self._get_table_column_types(conn, target_table)
        if only is not None:
            table_types = {c: t for c, t in table_types.items() if c in only}
        file_types = self._get_file_column_types(conn, filepath)

        if not file_types:
            # _get_file_column_types() swallows read errors and returns {} — with no
            # file-side types to compare against, every table column would otherwise
            # look "mismatched" here and trigger a doomed per-column scan against a
            # file we already know can't be read. Nothing useful to check; bail out
            # and let the file load proceed to surface the real read error.
            return

        for col in table_types:
            if col not in file_types:
                # Column entirely absent from the file — a missing-column case
                # (allowed under schema evolution, loaded as NULL), not a type
                # mismatch. Selecting a nonexistent column below would raise a
                # DuckDB Binder Error, not a TRY_CAST-detectable type issue.
                continue

            if table_types[col] == file_types[col]:
                continue  # exact type match, nothing to check

            # Escape embedded double-quotes in the column name (DuckDB's own
            # identifier-escaping convention) so a column name like `weird"col`
            # can't break out of the quoted identifier and malform this query.
            col_ident = quote_identifier(col)

            try:
                verdict = self._column_verdict(
                    conn, filepath, col_ident, table_types[col], file_types[col]
                )
                bad_value = 1 if verdict == 2 else None
                changed = verdict == 1
            except duckdb.Error as scan_error:
                reraise_if_interrupt(scan_error)
                # DuckDB's read_csv_auto infers a column's type from a sample of
                # rows (default ~20,480). A value beyond that sample that doesn't
                # fit the inferred type makes the scan itself raise a raw
                # ConversionException — before TRY_CAST ever sees the value. Don't
                # let that raw DuckDB error escape from validation code whose whole
                # point is producing a *clear* error: raise our own instead. A value
                # past the sample may still fit once the types come from every row.
                if self._read_differently(filepath, scan_error):
                    self._check_column_types(conn, filepath, target_table, source_name, only)
                    return
                filename = os.path.basename(filepath)
                raise CSVSchemaMismatchError(
                    "\n".join(
                        [
                            f"❌ Could not verify column type compatibility for '{filename}'",
                            "",
                            f"Column '{col}' is type {table_types[col]} in the existing table, "
                            "but this file could not be fully read while checking "
                            "compatibility — it likely contains a value that doesn't "
                            "match that type.",
                            "",
                            "To update the table schema:",
                            *self._schema_fix_instructions(source_name),
                            "",
                            "Note: Your CSV files in the folder will NOT be deleted.",
                            "      Just re-add the source pointing to the same folder.",
                        ]
                    )
                ) from None

            if bad_value is not None or changed:
                filename = os.path.basename(filepath)
                raise CSVSchemaMismatchError(
                    "\n".join(
                        [
                            *mismatch_text(filename, col, table_types[col], changed),
                            "",
                            "To rebuild the table from every file (the current table stays until "
                            f"the new one is ready): dango sync {source_name} --full-refresh",
                            "A CSV column whose files hold values of different types then loads "
                            "as text, exactly as written. A JSON file's values must have the "
                            "table's type (only new fields of an object are added).",
                            "",
                            "To update the table schema:",
                            *self._schema_fix_instructions(source_name),
                            "",
                            "Note: Your CSV files in the folder will NOT be deleted.",
                            "      Just re-add the source pointing to the same folder.",
                        ]
                    )
                )

    def _column_verdict(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        col_ident: str,
        table_type: str,
        file_type: str,
    ) -> int:
        """How a file's column fits *table_type*: 0 every value, 1 some value would change
        (rounded, zeros dropped, fields dropped), 2 some value cannot be converted."""
        row = conn.execute(
            f"SELECT max(CASE WHEN {unconvertible_where(col_ident, table_type)} "
            f"THEN 2 WHEN {changed_where(col_ident, table_type, file_type)} "
            f"THEN 1 ELSE 0 END), count({_ROW}) FROM {self._read_source(filepath)} AS {_ROW}"
        ).fetchone()
        return int(row[0] or 0) if row else 0

    def _report_type_changes(
        self,
        conn: duckdb.DuckDBPyConnection,
        target_schema: str,
        source_name: str,
        table_name: str,
        files: list[str],
    ) -> list[str]:
        """Print one line per column of the table made in this run that is not DuckDB's own type.

        A build table (``table_name=``, a full refresh) is compared with the live table, column
        by column: each column whose type differs is printed and returned as ``column: old ->
        new``. Any other column that some file reads as text is printed as text.
        """
        target = f"{quote_identifier(target_schema)}.{quote_identifier(table_name)}"
        now = self._get_table_column_types(conn, target)
        changes: list[str] = []
        if table_name != source_name and self._check_table_exists(conn, target_schema, source_name):
            live = self._get_table_column_types(
                conn, f"{quote_identifier(target_schema)}.{quote_identifier(source_name)}"
            )
            changes = [
                f"{column}: {live[column]} -> {kind}"
                for column, kind in now.items()
                if column in live and live[column] != kind
            ]
        changed = {line.split(": ", 1)[0] for line in changes}
        for line in changes:
            console.print(
                f"  [yellow]Column type changed: {escape(line)}. Models that use the column "
                "may need a cast.[/yellow]"
            )
        text = dict.fromkeys(c for f in files for c in sorted(self._text_columns.get(f, ())))
        for column in text:
            if column not in changed and column not in self._kept_types and now.get(column) == TEXT:
                console.print(
                    f"  [yellow]Column {escape(column)} is text, exactly as written: its values "
                    "do not all fit one type[/yellow]"
                )
        return changes

    def _validate_schema_match(
        self, conn: duckdb.DuckDBPyConnection, filepath: str, target_table: str, source_name: str
    ) -> None:
        """
        Validate that CSV file schema matches target table schema.
        Raises CSVSchemaMismatchError if schemas don't match (strict mode).

        Args:
            conn: DuckDB connection
            filepath: Path to CSV file to validate
            target_table: Target table name (schema.table)
            source_name: Source name (for error messages)

        Raises:
            CSVSchemaMismatchError: If schemas don't match
        """
        csv_columns = self._get_file_columns(conn, filepath)
        table_columns = self._get_table_columns(conn, target_table)

        # Compare column sets
        csv_set = set(csv_columns)
        table_set = set(table_columns)

        if csv_set != table_set:
            # Calculate differences
            new_columns = csv_set - table_set
            missing_columns = table_set - csv_set

            # Build clear error message
            filename = os.path.basename(filepath)
            error_lines = [
                f"❌ Schema mismatch detected in '{filename}'",
                "",
                f"Expected columns: {sorted(table_columns)}",
                f"File has columns: {sorted(csv_columns)}",
                "",
            ]

            if new_columns:
                error_lines.append(f"New columns in file: {sorted(new_columns)}")
            if missing_columns:
                error_lines.append(f"Missing columns in file: {sorted(missing_columns)}")

            error_lines.extend(
                [
                    "",
                    "To update the table schema:",
                    *self._schema_fix_instructions(source_name),
                    "",
                    "Note: Your CSV files in the folder will NOT be deleted.",
                    "      Just re-add the source pointing to the same folder.",
                ]
            )

            raise CSVSchemaMismatchError("\n".join(error_lines))

        # Column names match. Check types.
        self._check_column_types(conn, filepath, target_table, source_name)

    def _read_differently(self, filepath: str, error: BaseException) -> bool:
        """After a read failed on a value past DuckDB's sample, read the file so it fits.

        A CSV file reads the column the error names as text; a JSON file is read with its types
        worked out from every row. False when that was done already or cannot help.
        """
        if self._is_csv(filepath):
            column = converting_column(error)
            text = self._text_columns.setdefault(filepath, set())
            if column is None or column in text:
                return False
            text.add(column)
            return True
        if filepath in self._wide_reads or not can_read_wider(filepath, error):
            return False
        self._wide_reads.add(filepath)
        return True

    def _create_temp_table(
        self,
        conn: duckdb.DuckDBPyConnection,
        temp_table: str,
        filepath: str,
        filename_escaped: str,
        metadata: dict[str, Any],
        target_table: str | None = None,
        source_name: str = "",
    ) -> None:
        """Read *filepath* into *temp_table* with Dango's metadata columns.

        DuckDB works out column types from the first 20,480 rows, so a value further down that
        does not fit fails the read. The read is then repeated with that column as text (CSV) or
        with the types worked out from every row (JSON). Against an existing table
        (*target_table*) the file is checked again first, because its types and columns may now
        differ from the table's; if they no longer fit, the file fails with the original error
        (which says which value did not fit). A read that still fails raises its own error.
        """
        create = f"""
            CREATE TEMP TABLE {temp_table} AS
            SELECT
                *,
                '{filename_escaped}' AS _dango_filename,
                TIMESTAMP '{metadata["mtime"].strftime("%Y-%m-%d %H:%M:%S")}' AS _dango_file_mtime,
                CURRENT_TIMESTAMP AS _dango_loaded_at,
                false AS _dango_deleted,
                '{self._sql_quote(self._key(filepath))}' AS _dango_file_path
            FROM """
        # only this connection's temp copy: a same-named warehouse table is temp_leftovers' to judge
        conn.execute(f"DROP TABLE IF EXISTS temp.main.{temp_table}")
        first: duckdb.Error | None = None
        while True:
            try:
                conn.execute(create + self._read_source(filepath))
                return
            except duckdb.Error as exc:
                reraise_if_interrupt(exc)
                first = first or exc
                if not self._read_differently(filepath, exc):
                    raise
            conn.execute(f"DROP TABLE IF EXISTS temp.main.{temp_table}")
            if target_table is not None:
                try:
                    self._validate_schema_match(conn, filepath, target_table, source_name)
                except Exception as check:
                    reraise_if_interrupt(check)
                    raise first from None

    def _create_table_from_file(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        target_table: str,
        source_name: str,
    ) -> None:
        """Create table with schema inferred from first file"""
        temp_table = quote_identifier(f"_temp_schema_{int(datetime.now().timestamp())}")
        metadata = self._get_file_metadata(filepath)
        filename = os.path.basename(filepath)
        filename_escaped = self._sql_quote(filename)

        try:
            # Load to temp table with metadata columns
            self._create_temp_table(conn, temp_table, filepath, filename_escaped, metadata)

            # Create target table from temp (empty)
            conn.execute(f"""
                CREATE TABLE {target_table} AS
                SELECT * FROM {temp_table} WHERE 1=0
            """)

            conn.execute(f"DROP TABLE temp.main.{temp_table}")
        except BaseException as e:
            # A failed or interrupted read must not leave the temp copy of the file behind
            try:
                conn.execute(f"DROP TABLE IF EXISTS temp.main.{temp_table}")
            except Exception as cleanup_error:
                console.print(
                    f"    ⚠️  Failed to cleanup temp table {temp_table}: "
                    f"{rich_error_text(self.project_root, cleanup_error)}"
                )
            if isinstance(e, duckdb.Error) and not is_interrupt(e):
                # Same error type, without DuckDB's text (it quotes the file's rows)
                raise type(e)(f"Failed to read {filename}: {describe_file_error(e)}") from None
            raise

    def _load_new_file(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        target_table: str,
        source_name: str,
        skip_schema_check: bool = False,
        record_as: str | None = None,
        replaces: list[str] | None = None,
    ) -> bool:
        """Load a new file; its file record is written under *record_as* (default *source_name*).

        *replaces* are old paths of a moved file with this name: their rows and records go in
        the same transaction as the new rows, so a failed load keeps them.
        """
        filename = os.path.basename(filepath)
        temp_table = quote_identifier(f"_temp_{source_name}_{int(datetime.now().timestamp())}")

        try:
            self._raise_date_failure(filepath)
            if filepath in self._blank_files:
                console.print(f"    ⚠️  Skipping {filename} (0 rows)")
                self.empty_files.append(filename)
                return False
            # Validate schema matches table (strict mode - fail on any mismatch). With
            # allow_schema_changes the names may differ: the pre-validation checked the columns
            # the table had; a column added in this run must still fit the type it was added as
            if not skip_schema_check:
                self._validate_schema_match(conn, filepath, target_table, source_name)
            elif self._added_columns:
                self._check_column_types(
                    conn, filepath, target_table, source_name, only=self._added_columns
                )

            metadata = self._get_file_metadata(filepath)
            filename_escaped = self._sql_quote(filename)

            # Load to temp table
            self._create_temp_table(
                conn, temp_table, filepath, filename_escaped, metadata, target_table, source_name
            )

            row_count = conn.execute(f"SELECT COUNT(*) FROM {temp_table}").fetchone()[0]

            if row_count == 0:
                console.print(f"    ⚠️  Skipping {filename} (0 rows)")
                self.empty_files.append(filename)
                conn.execute(f"DROP TABLE temp.main.{temp_table}")
                return False

            # Insert into target (with NULL padding for missing columns)
            insert_sql, missing_cols = self._build_insert_select(conn, temp_table, target_table)
            if missing_cols:
                console.print(
                    f"    [dim]Note: {filename} missing columns {missing_cols} → loading as NULL[/dim]"
                )

            # The rows and the file's metadata row commit together: an interrupt or failure
            # between them keeps neither, so the next sync loads the file exactly once.
            conn.execute("BEGIN TRANSACTION")
            try:
                self._drop_replaced(
                    conn, replaces, target_table, record_as or source_name, filepath
                )
                conn.execute(insert_sql)
                self._write_record(
                    conn, record_as or source_name, filepath, metadata, row_count, "loaded"
                )
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise

            conn.execute(f"DROP TABLE temp.main.{temp_table}")

            console.print(f"    ✓ {filename}: {row_count:,} rows")
            return True

        except CSVSchemaMismatchError:
            # Schema mismatch - re-raise to fail-fast (don't suppress)
            raise
        except (Exception, KeyboardInterrupt) as e:
            # An interrupt is not a failed file: drop the temp table quietly, then stop the sync
            interrupted = isinstance(e, KeyboardInterrupt) or is_interrupt(e)
            if not interrupted:
                console.print(f"    ❌ Failed to load {filename}: {self._printable_error(e)}")
                self._record_failed_file(filepath, e)
            # Attempt cleanup of temp table
            try:
                conn.execute(f"DROP TABLE IF EXISTS temp.main.{temp_table}")
            except Exception as cleanup_error:
                # Log cleanup failure (don't hide it)
                console.print(
                    f"    ⚠️  Failed to cleanup temp table {temp_table}: {rich_error_text(self.project_root, cleanup_error)}"
                )
            if interrupted:
                raise KeyboardInterrupt from e
            return False

    def _reload_updated_file(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        target_table: str,
        source_name: str,
        skip_schema_check: bool = False,
        record_as: str | None = None,
        replaces: list[str] | None = None,
    ) -> bool:
        """Reload an updated file (transactional); record under *record_as* (default *source_name*)

        *replaces* are old paths of a moved file with this name, marked deleted in the same
        transaction (the delete below already clears the rows).
        """
        filename = os.path.basename(filepath)
        temp_table = quote_identifier(f"_temp_{source_name}_{int(datetime.now().timestamp())}")

        try:
            self._raise_date_failure(filepath)
            if filepath in self._blank_files:
                console.print(f"    ⚠️  Skipping {filename} (0 rows, keeping old version)")
                self._record_failed_file(
                    filepath,
                    None,
                    reason="the file now has no rows (empty or header only); its earlier rows "
                    "were kept",
                )
                return False
            # Validate schema matches table (strict mode - fail on any mismatch). With
            # allow_schema_changes the names may differ: the pre-validation checked the columns
            # the table had; a column added in this run must still fit the type it was added as
            if not skip_schema_check:
                self._validate_schema_match(conn, filepath, target_table, source_name)
            elif self._added_columns:
                self._check_column_types(
                    conn, filepath, target_table, source_name, only=self._added_columns
                )

            metadata = self._get_file_metadata(filepath)
            filename_escaped = self._sql_quote(filename)

            # Load to temp table
            self._create_temp_table(
                conn, temp_table, filepath, filename_escaped, metadata, target_table, source_name
            )

            row_count = conn.execute(f"SELECT COUNT(*) FROM {temp_table}").fetchone()[0]

            if row_count == 0:
                console.print(f"    ⚠️  Skipping {filename} (0 rows, keeping old version)")
                conn.execute(f"DROP TABLE temp.main.{temp_table}")
                self._record_failed_file(
                    filepath,
                    None,
                    reason="the file now has no rows (empty or header only); its earlier rows "
                    "were kept",
                )
                return False

            # Atomic swap
            conn.execute("BEGIN TRANSACTION")

            try:
                # A moved file's old paths go first, then this file's own rows (by its key)
                record = record_as or source_name
                self._drop_replaced(conn, replaces, target_table, record, filepath)
                conn.execute(
                    f"DELETE FROM {target_table} WHERE _dango_file_path = ?", [self._key(filepath)]
                )

                # Insert new data (with NULL padding for missing columns)
                insert_sql, missing_cols = self._build_insert_select(conn, temp_table, target_table)
                if missing_cols:
                    console.print(
                        f"    [dim]Note: {filename} missing columns"
                        f" {missing_cols} → loading as NULL[/dim]"
                    )
                conn.execute(insert_sql)

                # Update metadata
                self._write_record(
                    conn, record_as or source_name, filepath, metadata, row_count, "updated"
                )

                conn.execute("COMMIT")

                console.print(f"    🔄 {filename}: {row_count:,} rows (reloaded)")
                return True

            except BaseException:
                conn.execute("ROLLBACK")
                raise

            finally:
                conn.execute(f"DROP TABLE IF EXISTS temp.main.{temp_table}")

        except CSVSchemaMismatchError:
            # Schema mismatch - re-raise to fail-fast (don't suppress)
            raise
        except Exception as e:
            reraise_if_interrupt(e)
            console.print(f"    ❌ Failed to reload {filename}: {self._printable_error(e)}")
            self._record_failed_file(filepath, e)
            return False

    def _drop_replaced(
        self,
        conn: duckdb.DuckDBPyConnection,
        replaces: list[str] | None,
        target_table: str,
        record: str,
        loading: str,
    ) -> None:
        """Inside the load transaction of *loading*: remove the rows and records of a moved file's
        old paths (each by its own key)."""
        for old_path in replaces or []:
            if not self._delete_file_data(conn, old_path, target_table, record):
                raise RuntimeError("could not remove the rows of the file's earlier location")

    def _write_record(
        self,
        conn: duckdb.DuckDBPyConnection,
        record: str,
        filepath: str,
        metadata: dict[str, Any],
        rows: int,
        status: str,
    ) -> None:
        """Write *filepath*'s record, the one record of its key, in the caller's transaction.

        A record of the same key (a ``deleted`` one) or of the same path (the same file under the
        key of an earlier source folder) is replaced. A live record of the path with another key
        still owns rows: its rows were not removed with it, so the load fails and keeps them.
        """
        key = self._key(filepath)
        owner = conn.execute(
            "SELECT COUNT(*) FROM _dango_file_metadata WHERE source_name = ? AND file_path = ? "
            "AND file_key IS DISTINCT FROM ? AND status IS DISTINCT FROM 'deleted'",
            [record, filepath, key],
        ).fetchone()[0]
        if owner:
            raise RuntimeError("an earlier record of this file still owns rows")
        conn.execute(
            "DELETE FROM _dango_file_metadata WHERE source_name = ? "
            "AND (file_key = ? OR file_path = ?)",
            [record, key, filepath],
        )
        conn.execute(
            "INSERT INTO _dango_file_metadata (source_name, file_path, file_size, file_mtime, "
            "rows_loaded, status, loaded_at, file_key) VALUES (?, ?, ?, ?, ?, ?, "
            "CURRENT_TIMESTAMP, ?)",
            [record, filepath, metadata["size"], metadata["mtime"], rows, status, key],
        )

    def _remove_gone_file(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        target_table: str | None,
        record: str,
    ) -> bool:
        """A file that is no longer picked up: remove its rows and mark its record deleted.

        One transaction: a failure (or interrupt) keeps both as they were, so the file stays
        recorded and the next sync tries again. A failure is named in ``failed_files`` (the
        load is then ``partial``) and False is returned. *target_table* None: the table is gone,
        there is no row to remove, only the record is marked.
        """
        filename = os.path.basename(filepath)
        self._delete_problem = "the warehouse refused the change"
        try:
            conn.execute("BEGIN TRANSACTION")
            try:
                if target_table is None:
                    self._mark_deleted(conn, filepath, record)
                    removed = True
                else:
                    removed = self._delete_file_data(conn, filepath, target_table, record)
                conn.execute("COMMIT" if removed else "ROLLBACK")
            except BaseException:
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
                raise
        except Exception as e:
            reraise_if_interrupt(e)
            console.print(f"    ❌ Failed to delete {filename}: {self._printable_error(e)}")
            self._delete_problem = self._delete_problem_text(e)
            removed = False
        if not removed:
            self._record_failed_file(
                filepath,
                None,
                reason=f"the file is no longer picked up, but its rows could not be removed "
                f"({self._delete_problem}); they were kept",
            )
            self._undeleted.add(filename)
        return removed

    @staticmethod
    def _delete_problem_text(error: BaseException) -> str:
        """Why a delete failed, holding nothing from the table (DuckDB's text can quote a key)."""
        if isinstance(error, duckdb.Error):
            return describe_file_error(error)
        return type(error).__name__

    @staticmethod
    def _mark_deleted(conn: duckdb.DuckDBPyConnection, filepath: str, source_name: str) -> None:
        """Mark a file's record deleted (its rows are gone)."""
        conn.execute(
            """
            UPDATE _dango_file_metadata
            SET status = 'deleted', loaded_at = CURRENT_TIMESTAMP
            WHERE source_name = ? AND file_path = ?
        """,
            [source_name, filepath],
        )

    def _delete_file_data(
        self,
        conn: duckdb.DuckDBPyConnection,
        filepath: str,
        target_table: str,
        source_name: str,
    ) -> bool:
        """Remove a recorded file's rows (by its key) and mark its record deleted.

        Runs inside the caller's transaction (``_remove_gone_file``, ``_drop_replaced``): on a
        failure it prints the reason and returns False, and the caller rolls back. A key is one
        file's: the rows of another file, of the same name or not, are never touched.
        """
        filename = os.path.basename(filepath)
        key = self._record_keys.get(filepath) or self._key(filepath)

        try:
            conn.execute(f"DELETE FROM {target_table} WHERE _dango_file_path = ?", [key])

            self._mark_deleted(conn, filepath, source_name)

            console.print(f"    🗑️  {filename} (removed)")
            return True

        except Exception as e:
            reraise_if_interrupt(e)
            console.print(f"    ❌ Failed to delete {filename}: {self._printable_error(e)}")
            self._delete_problem = self._delete_problem_text(e)
            return False


def _same_file(one: str, other: str) -> bool:
    """True when two paths reach one file (a case-only rename on a case-insensitive volume)."""
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def _still_there(
    listed: set[str], listing: FileListing, directory: Path, setting: Path, path: str
) -> bool:
    """True when the file of a recorded *path* is still in the source folder (listed or not).

    A record of a project copied or moved before 1.0.15 names the old project's file: its place
    in this folder is its path below the relative ``directory`` setting (``file_keys``).
    """
    if path in listed or path in listing.kept or path in listing.duplicates:
        return True
    if _inside(path, directory):
        return os.path.lexists(path)
    guessed = below_setting(path, setting)
    return guessed is not None and os.path.lexists(os.path.join(directory, *guessed.split("/")))


def _inside(path: str, directory: Path) -> bool:
    """True when *path* is in *directory* or below it (letter case as the OS compares it)."""
    folder = os.path.normcase(os.path.abspath(directory))
    try:
        return os.path.commonpath([os.path.normcase(os.path.abspath(path)), folder]) == folder
    except ValueError:  # another drive on Windows
        return False


def check_duplicate_filenames(project_root: Path, config: CSVSourceConfig) -> dict[str, Any] | None:
    """Read-only pre-check for callers that drop data before load() (full refresh)."""
    directory = config.directory
    if not directory.is_absolute():
        directory = project_root / directory
    files = list_source_files(directory, config.file_pattern, SUPPORTED_READ_FUNCTIONS).files
    dupes = {n: p for n, p in CSVLoader._group_by_name(files).items() if len(p) > 1}
    return CSVLoader._duplicate_filename_error(directory, dupes) if dupes else None
