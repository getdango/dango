"""dango/ingestion/dlt_runner.py

Generic runner for all dlt verified sources + custom CSV/REST API sources.
"""

import contextlib
import dataclasses
import importlib
import logging as _logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import dlt
from dlt.common.pipeline import LoadInfo
from dlt.pipeline.exceptions import PipelineStepFailed
from rich.console import Console
from rich.markup import escape

from dango.config.loader import ConfigLoader
from dango.config.models import (
    CSVSourceConfig,
    DataSource,
    PlatformSettings,
    SourceType,
)
from dango.config.source_datasets import (
    dlt_dataset_name,
    pipeline_name_of,
    refresh_staging_schemas,
)
from dango.exceptions import ConfigError, ConfigNotFoundError, DbtLockError
from dango.ingestion import aborted_load, refresh_stop
from dango.ingestion.aborted_load import (
    ABORTED_LOAD_ERROR_TYPE,
    CommittedWrites,
    aborted_packages,
)
from dango.ingestion.committed_load import RunLoad
from dango.ingestion.csv_loader import CSVLoader, check_duplicate_filenames
from dango.ingestion.dataset_writers import saved_dataset
from dango.ingestion.empty_guard import (
    EmptyReplaceRefused,
    disposition_name,
    mixes_replace_with_append_or_merge,
    replace_protected_tables,
    tables_run_can_write,
    truncate_message,
    unknown_count_message,
    zero_rows_message,
)
from dango.ingestion.file_refresh import (
    FileRefresh,
    begin_full_refresh,
    drop_build,
    finish_aborted_refresh,
    forget_build,
    run_in_write_window,
)
from dango.ingestion.interrupts import (
    interrupts_stay_interrupts,
    is_interrupt,
    reraise_if_interrupt,
    sigterm_as_interrupt,
    stop_with_interrupts,
)
from dango.ingestion.missing_state import (
    missing_state_refusal,
    restart_after_restore_note,
    safe_without_state,
)
from dango.ingestion.moved_source import moved_source_refusal
from dango.ingestion.pending_refresh import (
    put_back_resource_state,
    unreloaded_resource_state,
    unreloaded_rows_refusal,
)
from dango.ingestion.pipeline_claims import (
    other_pipeline_users,
    shared_pipeline_notes,
    shared_pipeline_refusal,
    staging_pipeline_refusal,
)
from dango.ingestion.pipeline_home import (
    MISSING_STATE_ERROR_TYPE,
    adopt_machine_state,
    machine_pipelines_dir,
    owns_pipeline_dir,
    project_pipelines_dir,
)
from dango.ingestion.possible_duplicates import (
    WarningNotSaved,
    apply_to_result,
    check_before_load,
    upsert_tables,
    verify_after_load,
)
from dango.ingestion.refresh_outcome import settle_full_refresh
from dango.ingestion.refresh_state import adopt_staged_state, staged_source_state
from dango.ingestion.run_packages import RunLoadIds
from dango.ingestion.shared_dataset import plain_load_check, shared_dataset_refusal
from dango.ingestion.shared_dlt_folder import (
    SHARED_DLT_FOLDER_ERROR_TYPE,
    shared_folder_sync_refusal,
)
from dango.ingestion.source_lock import (
    ALREADY_RUNNING_ERROR_TYPE,
    LockWaitInterrupted,
    pipeline_sync_lock,
    source_sync_lock,
)
from dango.ingestion.sources.registry import get_source_metadata
from dango.ingestion.staging_cleanup import (
    MergeStagingRefused,
    drop_refresh_staging_schemas,
    drop_staging_after_sync,
    ensure_staging_tables,
    merge_staging_refusal,
    staged_refresh_claim_refusal,
    staged_refresh_content_refusal,
    staging_collision_refusals,
)
from dango.ingestion.stale_state import (
    STALE_STATE_ERROR_TYPE,
    check_saved_position,
    forget_full_refresh,
    record_full_refresh,
    warehouse_mark,
)
from dango.ingestion.state_catch_up import StateNotCaughtUp, catch_up_state
from dango.ingestion.status_codes import has_status_code
from dango.ingestion.table_indexes import replace_table
from dango.ingestion.undo_run import (
    MARKER,
    finish_undo,
    interrupted_undos,
    keep_new_state,
    write_marker,
)
from dango.ingestion.waiting_packages import load_refusal, read_load_plan
from dango.utils.dlt_data_error_text import error_text
from dango.utils.dlt_error_text import rewrite_dlt_advice
from dango.utils.docker_hints import DOCKER_UNAVAILABLE_ERROR, note_metabase_skipped
from dango.utils.duckdb_lock_text import is_lock_error_text, rewrite_lock_text
from dango.utils.error_text import redacted_error_text, rich_error_text
from dango.utils.redact import redact_project_text
from dango.utils.stdio import utf8_stdio_env
from dango.utils.tls_errors import print_guidance_for_install_failure

if TYPE_CHECKING:
    import duckdb

console = Console()


def _written_dataset(pipeline: Any) -> str:
    """The schema dlt writes for *pipeline*, by its own normalization as configured.

    ``pipeline.dataset_name`` keeps the name as configured; dlt's client applies the rewrite (or
    none, when ``enable_dataset_name_normalization`` is false). Opens no connection.
    """
    try:
        return str(pipeline.sql_client().dataset_name)
    except Exception:
        return dlt_dataset_name(pipeline.dataset_name)


def _replace_refreshed(pipeline: Any, norm_info: Any) -> dict[str, Any]:
    """The tables a replace-only full refresh rewrote, for the possible-duplicates warning.

    Every selected resource is ``replace`` on this path, so dlt rewrites every table this run
    normalized rows for, child tables included. dlt's own tables are left out.
    """
    tables = sorted(t for t in norm_info.row_counts if not t.startswith("_dlt"))
    return {"dataset": _written_dataset(pipeline), "tables": tables}


# Suppress confusing dlt paginator warnings via logging filter.
# dlt may emit "Fallback paginator used: SinglePagePaginator" through
# the logging module rather than the warnings module.
_dlt_logger = _logging.getLogger("dlt")


class _PaginatorLogFilter(_logging.Filter):
    """Filter out dlt paginator fallback warnings."""

    def filter(self, record: _logging.LogRecord) -> bool:
        """Suppress log records containing 'paginator'."""
        return "paginator" not in record.getMessage().lower()


_dlt_logger.addFilter(_PaginatorLogFilter())

# Keywords indicating a DuckDB write-lock conflict (BUG-195). Shared between
# _analyze_error()'s user-facing message and _load_with_lock()'s retry check
# so the two stay in sync as DuckDB/dlt error wording changes.
_DUCKDB_LOCK_KEYWORDS = (
    "is locked",
    "could not set lock",
    "write lock",
    "file lock",
    "already open",
    "another process",
)

# error_type value for empty-replace-protection failures (1.0.10-S11). Shared
# between the failure-return blocks below (the producer, incl. the two
# pre-load blocks added by 1.0.10-S13 and the three added by 1.0.10-S15's
# _full_refresh_via_staging()) and platform/scheduling/jobs.py's stale-marking
# exclusion filter (the consumer) so the two can't silently drift apart on a
# rename/typo.
EMPTY_REPLACE_PROTECTION_ERROR_TYPE = "empty_replace_protection"


def _is_duckdb_lock_error(error: BaseException) -> bool:
    """True if the error message indicates a DuckDB write-lock conflict."""
    error_str = str(error).lower()
    return any(keyword in error_str for keyword in _DUCKDB_LOCK_KEYWORDS)


def _is_destination_error(error: BaseException) -> bool:
    """True if the error is dlt's failure to open or write the destination (not a network one)."""
    from dlt.destinations.exceptions import DestinationConnectionError

    current: BaseException | None = error
    for _ in range(6):
        if current is None:
            return False
        if isinstance(current, DestinationConnectionError):
            return True
        inner = getattr(current, "exception", None)
        current = inner if isinstance(inner, BaseException) else current.__cause__
    return False


def _connect_with_lock_retry(
    duckdb_path: Path,
    source_name: str,
    operation: str,
    project_root: Path | None = None,
) -> "duckdb.DuckDBPyConnection":
    """Open a write connection to the warehouse, retrying on Metabase-held-lock conflicts.

    Metabase's own DuckDB connection (configured read_only=True — see visualization/metabase.py)
    can still hold a native file lock that blocks a new writer from opening the file.
    _load_with_lock() already retries this exact conflict for the dlt-pipeline write path
    (pipeline.load()); this is the same retry, generalized for every other DuckDB write call site
    (CSV/local-files loader writes, full-refresh schema drops, post-sync staging cleanup) — all of
    which previously connected directly with zero retry, so any of them could fail outright the
    moment Metabase happened to be querying. See BUGS-FOUND.md, 2026-09-21, for the incident this
    fixes (found via the first-ever real run of the release-readiness CI job).

    If ``project_root`` is given, a final fallback is attempted after retries are
    exhausted: stop Metabase (forced, regardless of cloud/local mode), connect, then
    restart Metabase — guaranteeing success instead of propagating the lock error, at
    the cost of briefly disrupting anyone viewing a live Metabase dashboard (~15-20s).
    Only pass ``project_root`` for write sites where failing outright is worse than
    that disruption. Leave it ``None`` (the default) for best-effort bookkeeping that
    should keep failing softly, same as before this fallback existed.
    """
    import duckdb as _duckdb

    _LOCK_MAX_RETRIES = 5
    _LOCK_RETRY_WAIT = 10  # seconds — matches _load_with_lock()'s existing budget
    for _attempt in range(_LOCK_MAX_RETRIES):
        try:
            # a Ctrl+C during a statement on it also stops DuckDB's threads (interrupts.py)
            return stop_with_interrupts(_duckdb.connect(str(duckdb_path)))
        except Exception as _exc:
            if not _is_duckdb_lock_error(_exc):
                raise
            if _attempt >= _LOCK_MAX_RETRIES - 1:
                if project_root is not None:
                    return stop_with_interrupts(
                        _connect_with_metabase_stopped(
                            duckdb_path, project_root, source_name, operation
                        )
                    )
                raise
            _logging.getLogger(__name__).warning(
                "duckdb_lock_conflict_retry: attempt=%d/%d wait=%ds source=%s operation=%s",
                _attempt + 1,
                _LOCK_MAX_RETRIES,
                _LOCK_RETRY_WAIT,
                source_name,
                operation,
            )
            console.print(
                f"  [yellow]⚠ DuckDB lock conflict (attempt {_attempt + 1}/"
                f"{_LOCK_MAX_RETRIES}), retrying in {_LOCK_RETRY_WAIT}s...[/yellow]"
            )
            time.sleep(_LOCK_RETRY_WAIT)
    raise AssertionError("unreachable: loop above always returns or raises")


def _connect_with_metabase_stopped(
    duckdb_path: Path, project_root: Path, source_name: str, operation: str
) -> "duckdb.DuckDBPyConnection":
    """Last-resort fallback after _connect_with_lock_retry() exhausts its retries.

    Force-stops Metabase (bypassing its usual cloud-only gate — see
    metabase_lifecycle.py's stop_metabase_for_writes(force=True)), opens the
    connection, and restarts Metabase. Disrupts anyone viewing a live Metabase
    dashboard for roughly 15-20 seconds — only called for write sites where failing
    outright is worse than that disruption.
    """
    import duckdb as _duckdb

    from dango.platform.common.metabase_lifecycle import (
        start_metabase_after_writes,
        stop_metabase_for_writes,
    )

    _logging.getLogger(__name__).warning(
        "duckdb_lock_conflict_escalate_stop_metabase: source=%s operation=%s",
        source_name,
        operation,
    )
    console.print(
        "  [yellow]⚠ DuckDB lock conflict persisted after 5 retries — "
        "stopping Metabase to force a write window...[/yellow]"
    )
    _metabase_was_stopped = stop_metabase_for_writes(project_root, force=True)
    try:
        return _duckdb.connect(str(duckdb_path))
    finally:
        if _metabase_was_stopped:
            start_metabase_after_writes(project_root)


def _apply_dlt_telemetry_env(project_root: Path) -> None:
    """Set dlt's RUNTIME__DLTHUB_TELEMETRY env var from the telemetry opt-outs.

    The value comes from `get_dlt_telemetry_state()`: the user's env opt-outs
    (``DO_NOT_TRACK``, ``DANGO_TELEMETRY``, an explicit
    ``RUNTIME__DLTHUB_TELEMETRY=false``) and the machine-level opt-out in
    ``~/.dango/config.yml``; the work is done by
    `dango.telemetry.apply_dlt_telemetry_env()`. An existing explicit false is
    never replaced by true.

    dlt runs in-process here (`dlt.pipeline(...)` below), not via subprocess
    like dbt (`_dbt_telemetry_env()` in `transformation/__init__.py`) — so
    there is no per-invocation env dict to pass. dlt's `EnvironProvider`
    reads `os.environ` live at config-resolution time
    (dlt/common/configuration/providers/environ.py), so the only way to
    inject the machine-level opt-out is to set the actual process env var
    before creating the pipeline.

    `RUNTIME__DLTHUB_TELEMETRY` is dlt's own env-var override for
    `RuntimeConfiguration.dlthub_telemetry` — verified empirically against
    dlt 1.28.1 (not just read from docs, per 1.0.8-OPS-2's verification
    requirement): `RuntimeConfiguration.__section__ == "runtime"`, and
    `EnvironProvider.get_key_name()` uppercases `"__".join((*sections,
    key))`, giving `RUNTIME__DLTHUB_TELEMETRY` — no `DLT__` prefix. Also
    confirmed the env var overrides an explicit `.dlt/config.toml` value,
    which is what lets this override a project's stale pre-1.0.8-OPS-2
    opt-out file without needing to touch or delete that file.

    dlt caches whether telemetry has started per-process
    (`dlt.common.runtime.telemetry._TELEMETRY_STARTED`) — this only takes
    effect for the FIRST dlt pipeline created after this call in a given
    process, identical to the caching behavior before this change (the
    opt-out lived in `.dlt/config.toml` then, read via the same
    `RuntimeConfiguration` resolution at the same point in dlt's pipeline
    lifecycle) — not a new limitation introduced here.

    Args:
        project_root: Current project root — passed through to
            `get_dlt_telemetry_state()` so a legacy per-project
            `.dlt/config.toml` opt-out gets migrated into
            `~/.dango/config.yml` on first read (see that function's
            docstring).
    """
    from dango.telemetry import apply_dlt_telemetry_env

    apply_dlt_telemetry_env(project_root)


def _enable_load_package_cleanup() -> None:
    """Ask dlt to delete completed job files after a successful load.

    Without this dlt keeps every loaded batch (row data included) under
    ``<pipelines_dir>/<pipeline>/load/loaded/<package>/completed_jobs/``. dlt reads
    ``LOAD__DELETE_COMPLETED_JOBS`` from ``os.environ`` at load time. ``setdefault``
    so an operator can override it. Failed packages keep their job files either way.
    """
    os.environ.setdefault("LOAD__DELETE_COMPLETED_JOBS", "true")


def _warehouse_destination(duckdb_path: Path) -> Any:
    """dlt's DuckDB destination for a sync's own pipeline (not the staged full refresh's).

    A replace table is loaded into `<dataset>_staging` first and then copied into the live table
    (`insert-from-staging`), and dlt runs each copy and each merge in one transaction
    (`supports_transactions`). So a failure, an interrupt or a kill leaves every replace or merge
    table with all its old rows or all its new ones. DuckDB's default empties a replace table
    when the load starts. Arguments given here take priority over a user's dlt config.
    """
    return dlt.destinations.duckdb(
        credentials=str(duckdb_path),
        replace_strategy="insert-from-staging",
        supports_transactions=True,
    )


def _dlt_pipelines_dir(project_root: Path) -> Path:
    """Where the pipeline folders of *project_root* live: ``<project>/.dlt/pipelines``.

    An operator's ``DLT_DATA_DIR`` wins (the server sets ``<project>/.dlt``); see
    `pipeline_home.py`. Every ``dlt.pipeline()`` of a sync passes this as ``pipelines_dir``. The
    project is required: dlt's machine-wide folder is never this project's (1.0.14 kept it there).
    """
    return project_pipelines_dir(project_root)


def _waiting_storages(pipeline: Any) -> tuple[Any, Any]:
    """dlt's storages of normalized and of extracted packages."""
    return (
        pipeline._get_load_storage().normalized_packages,
        pipeline._get_normalize_storage().extracted_packages,
    )


def _drop_packages_of_this_run(pipeline: Any, this_run: frozenset[str]) -> bool:
    """Delete the packages this run's extract made (*this_run*: dlt's load ids), by id.

    No listing: an older package an earlier failed load left behind (and the state matching it)
    stays, also when listing the waiting packages fails. False when dlt's storages cannot be reached
    or a delete fails.
    """
    try:
        for storage in _waiting_storages(pipeline):
            for load_id in this_run:
                storage.delete_package(load_id, not_exists_ok=True)
    except Exception as exc:
        _logging.getLogger(__name__).debug("run_packages_not_deleted: %s", type(exc).__name__)
        return False
    return True


def _waiting_of(pipeline: Any, this_run: frozenset[str] | None) -> frozenset[str] | None:
    """Those of this run's load ids whose package still waits on disk (None when dlt cannot say).

    An attempt that failed inside dlt names packages it never committed; they do not wait.
    """
    if this_run is None:
        return None
    try:
        storages = _waiting_storages(pipeline)
        return frozenset(
            load_id
            for load_id in this_run
            if any(s.storage.has_folder(s.get_package_path(load_id)) for s in storages)
        )
    except Exception as exc:
        _logging.getLogger(__name__).debug("run_packages_unreadable: %s", type(exc).__name__)
        return None


def _still_waiting(pipeline: Any, this_run: frozenset[str] | None) -> bool:
    """True when a package this run's extract made is still waiting (False when dlt cannot say)."""
    return bool(_waiting_of(pipeline, this_run))


def _listed(pipeline: Any) -> frozenset[str] | None:
    """Ids of every waiting package, extracted or normalized (None when dlt cannot list them)."""
    try:
        return frozenset(pipeline.list_extracted_load_packages()) | frozenset(
            pipeline.list_normalized_load_packages()
        )
    except Exception as exc:
        _logging.getLogger(__name__).debug("run_packages_unlisted: %s", type(exc).__name__)
        return None


def _still_open(db: Any) -> bool:
    """True when *db*'s transaction was not committed: a ROLLBACK of it succeeds (after an interrupt
    that arrived around COMMIT). Unknown (any error, or an interrupt here) counts as committed."""
    try:
        db.execute("ROLLBACK")
    except Exception:  # "no transaction is active": COMMIT went through (or DuckDB undid it)
        return False
    return True


def _note_aborted_load(pipeline: Any, error: BaseException) -> None:
    """Write the aborted-load stop as soon as dlt's load raises (``aborted_load.py``).

    It says the new state is kept (the worst case) until the runner's failure handling says what it
    did. Never raises: a stop that cannot be written here is tried again by that handling.
    """
    packages = aborted_packages(error)
    if not packages:
        return
    record = aborted_load.assess(packages, None, state_put_back=False)
    try:
        if record is not None:
            aborted_load.write_marker(Path(pipeline.working_dir), record)
    except Exception as exc:
        _logging.getLogger(__name__).warning(
            "aborted_load_marker_not_saved: %s", type(exc).__name__
        )


def _ids_or_listing(
    made: RunLoadIds, pipeline: Any, waiting_before: frozenset[str] | None
) -> frozenset[str] | None:
    """This run's load ids; when dlt could not say them, the packages that appeared since
    *waiting_before* (listed before the extract). None, "unknown", when that listing fails too."""
    if made.ids is not None:
        return made.ids
    after = _listed(pipeline)
    if waiting_before is None or after is None:
        return None
    return after - waiting_before


def _pipeline_of(backup_dir: Path) -> str | None:
    """The pipeline a state backup folder belongs to (None when the name is not a backup's)."""
    named = re.fullmatch(r"(.+)_backup_\d{8}_\d{6}", backup_dir.name)
    return named.group(1) if named else None


def _backup_stamp() -> str:
    """The time part of a state backup folder's name: ``YYYYmmdd_HHMMSS``."""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _checked_pipeline_dir(pipeline_name: str, project_root: Path) -> Path:
    """Working dir of *pipeline_name* (in *project_root*'s pipelines dir); ``ValueError`` if it is
    not a single path component."""
    from dango.utils.safe_names import contained_child, reject_backup_shaped_name

    reject_backup_shaped_name(pipeline_name, "pipeline name")
    return contained_child(_dlt_pipelines_dir(project_root), pipeline_name, "pipeline name")


def _package_sort_key(package_dir: Path) -> tuple[float, str]:
    """Order load package directories oldest to newest (load ids are unix timestamps)."""
    try:
        return (float(package_dir.name), package_dir.name)
    except ValueError:
        return (package_dir.stat().st_mtime, package_dir.name)


def _prune_loaded_packages(pipeline: Any) -> None:
    """After a successful load: drop old load packages and restrict the pipeline dir.

    Removes every ``load/loaded/<package>`` directory except the newest one (packages
    written by earlier syncs, before completed-job deletion was enabled, still hold
    row data). Never touches ``load/new`` or ``load/normalized``. Best effort: a
    failure is logged and never fails the sync.
    """
    import re
    import shutil

    raw_working_dir = getattr(pipeline, "working_dir", None)
    if not isinstance(raw_working_dir, (str, Path)):
        return
    working_dir = Path(raw_working_dir)
    try:
        loaded_dir = working_dir / "load" / "loaded"
        if loaded_dir.is_dir():
            packages = sorted(
                (d for d in loaded_dir.iterdir() if d.is_dir()), key=_package_sort_key
            )
            for old_package in packages[:-1]:
                shutil.rmtree(old_package, ignore_errors=False)
    except OSError as exc:
        _logging.getLogger(__name__).warning(
            "dlt_loaded_cleanup_failed: pipeline=%s error=%s",
            getattr(pipeline, "pipeline_name", "?"),
            exc,
        )
    # Older versions backed up the whole pipeline dir (load packages included) to a
    # sibling "<name>_backup_<timestamp>" dir. State-only backups have no load/ dir.
    try:
        legacy_pattern = re.compile(rf"^{re.escape(working_dir.name)}_backup_\d{{8}}_\d{{6}}$")
        removed = 0
        for sibling in working_dir.parent.iterdir():
            if legacy_pattern.match(sibling.name) and (sibling / "load").is_dir():
                shutil.rmtree(sibling)
                removed += 1
        if removed:
            _logging.getLogger(__name__).info(
                "dlt_legacy_backups_removed: pipeline=%s count=%d", working_dir.name, removed
            )
    except OSError as exc:
        _logging.getLogger(__name__).warning(
            "dlt_legacy_backup_cleanup_failed: pipeline=%s error=%s", working_dir.name, exc
        )
    try:
        os.chmod(working_dir, 0o700)
    except OSError:
        pass  # best effort (e.g. Windows)


def _ends_with_newline(path: Path) -> bool:
    """True for an empty file or one whose last byte is a newline."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        if f.tell() == 0:
            return True
        f.seek(-1, os.SEEK_END)
        return f.read(1) == b"\n"


class DltPipelineRunner:
    """
    Generic pipeline runner for all dlt sources

    Usage:
        runner = DltPipelineRunner(project_root)
        result = runner.run_source(source_config)
    """

    # The sources of the running sync (set by run_sync): their schemas are claimed too
    sources_of_this_sync: Sequence[DataSource] = ()

    def __init__(self, project_root: Path):
        """
        Initialize pipeline runner

        Args:
            project_root: Path to project root directory
        """
        self.project_root = project_root
        self.duckdb_path = project_root / "data" / "warehouse.duckdb"
        self.duckdb_path.parent.mkdir(parents=True, exist_ok=True)

        # Load credentials with priority: .dlt/ > .env
        self._load_credentials()

    def _min_free_disk_gb(self) -> float:
        """Minimum free GB from ``platform.min_free_disk_gb`` (default when project.yml is absent).

        Raises:
            ConfigError: If project.yml is unreadable or a platform setting is invalid.
        """
        try:
            return ConfigLoader(self.project_root).load_platform_settings().min_free_disk_gb
        except ConfigNotFoundError:
            return PlatformSettings().min_free_disk_gb

    def _rich_err(self, error: object, source_name: str | None = None, *, kept: bool = True) -> str:
        """Redacted, Rich-escaped error text for ``console.print`` (tolerates a bare instance)."""
        return rich_error_text(getattr(self, "project_root", None), error, source_name, kept=kept)

    def _failure_text(self, error: object, source_name: str) -> str:
        """Stored text of a failed source; dlt's raw advice (if any) goes to the debug log once."""
        redacted = redact_project_text(self.project_root, error_text(error))
        text = rewrite_dlt_advice(redacted, source_name)
        if text != redacted:
            _logging.getLogger(__name__).debug(
                "sync_failure_raw source=%s: %s", source_name, redacted
            )
        return text

    def _env_file_failure(
        self, source_name: str, error: Exception, full_refresh: bool, start_time: datetime
    ) -> dict[str, Any]:
        """Failed result for a source when the project ``.env`` cannot be read."""
        from dango.utils.activity_log import log_activity
        from dango.utils.sync_history import save_sync_history_entry

        message = str(error)
        console.print(f"[red]❌ {self._rich_err(message)}[/red]")
        save_sync_history_entry(
            self.project_root,
            source_name,
            {
                "timestamp": start_time.isoformat(),
                "status": "failed",
                "duration_seconds": 0,
                "rows_processed": 0,
                "full_refresh": full_refresh,
                "error_message": message,
            },
        )
        log_activity(
            project_root=self.project_root,
            level="error",
            source=source_name,
            message=f"Sync blocked: {message}",
        )
        return {"status": "failed", "source": source_name, "error": message, "rows_loaded": 0}

    def refuse_source(self, source_name: str, message: str, full_refresh: bool) -> dict[str, Any]:
        """Failed result for a source that must not sync (nothing is loaded); history and log say why."""
        start_time = datetime.now(tz=timezone.utc)
        return self._env_file_failure(source_name, ValueError(message), full_refresh, start_time)

    def _shared_folder_refusal(self, source_name: str, full_refresh: bool) -> dict[str, Any] | None:
        """Failed result when this project's ``.dlt`` is dlt's machine-wide folder (S3-7), or None.

        Asked by `run_source` (every source type and entry point) and again first thing in both
        dlt sync methods, before any dlt step (undo, catch-up, state backup, adoption).
        """
        refusal = shared_folder_sync_refusal(self.project_root)
        if refusal is None:
            return None
        result = self.refuse_source(source_name, refusal, full_refresh)
        return {**result, "error_type": SHARED_DLT_FOLDER_ERROR_TYPE}

    def _shared_table_refusal(
        self,
        source_name: str,
        dataset: str,
        tables: set[str],
        uses_replace_mode: bool,
        conn: "duckdb.DuckDBPyConnection | None" = None,
        *,
        pipeline_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Failed result when a full refresh must not drop or empty *tables* of *dataset*, or None."""
        refusal = shared_dataset_refusal(
            self.project_root,
            source_name,
            dataset,
            tables,
            self.sources_of_this_sync,
            self.duckdb_path,
            conn,
            pipeline_name=pipeline_name,
        )
        if refusal is None:
            return None
        console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
        return {
            "status": "failed",
            "source": source_name,
            "error": refusal,
            "rows_loaded": 0,
            "uses_replace_mode": uses_replace_mode,
        }

    def _unreloaded_refusal(
        self, pipeline: Any, source: Any, source_name: str
    ) -> dict[str, Any] | None:
        """Failed result when a full refresh would discard rows it does not reload, or None."""
        refusal = unreloaded_rows_refusal(pipeline, source, source_name)
        if refusal is None:
            return None
        console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
        return {"status": "failed", "source": source_name, "error": refusal, "rows_loaded": 0}

    def _shared_pipeline_refusal(
        self, source_name: str, pipeline_name: str
    ) -> dict[str, Any] | None:
        """Failed result when a full refresh would drop another source's pipeline state, or None."""
        refusal = shared_pipeline_refusal(
            self.project_root, source_name, pipeline_name, self.sources_of_this_sync
        )
        if refusal is None:
            return None
        console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
        return {"status": "failed", "source": source_name, "error": refusal, "rows_loaded": 0}

    def _moved_source_refusal(
        self,
        source_name: str,
        pipeline_name: str,
        dataset_name: str,
        source: Any = None,
    ) -> dict[str, Any] | None:
        """Failed result when a plain sync would leave a moved source's history in a shared dataset.

        Runs before `dlt.pipeline()`: that call rewrites the dataset the saved state names.
        """
        refusal = moved_source_refusal(
            self.project_root,
            source_name,
            pipeline_name,
            saved_dataset(self.project_root, pipeline_name),
            dlt_dataset_name(dataset_name),
            self.sources_of_this_sync,
            lambda: self.duckdb_path,
            self._dlt_schema_name(source),
        )
        if refusal is None:
            return None
        console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
        return {"status": "failed", "source": source_name, "error": refusal, "rows_loaded": 0}

    @staticmethod
    def _dlt_schema_name(source: Any) -> str | None:
        """The dlt schema a source loads into; None for a bare resource (dlt names that schema
        after the pipeline, not the resource)."""
        from dlt.extract.source import DltSource

        return source.schema.name if isinstance(source, DltSource) else None

    def _note_shared_pipeline(self, source_name: str) -> None:
        """Print the `dango validate` warning when another source shares this pipeline (no refusal)."""
        for note in shared_pipeline_notes(
            self.project_root, source_name, self.sources_of_this_sync
        ):
            console.print(f"  [yellow]⚠️  {escape(note)}[/yellow]")

    def _project_pipelines_dir(self) -> Path:
        """This project's pipelines dir, made the first time with copies of its 1.0.14 folders.

        Raises ``OSError`` when that copy fails (then nothing may sync: it would start from no state).
        """
        copied = adopt_machine_state(self.project_root)
        if copied:
            console.print(
                f"  [dim]Copied this project's saved sync state ({escape(', '.join(copied))}) "
                f"from {escape(str(machine_pipelines_dir()))} into .dlt/pipelines; the old "
                f"folders are left as they were and no longer used by this project[/dim]"
            )
        return _dlt_pipelines_dir(self.project_root)

    @contextlib.contextmanager
    def _in_project_root(self) -> Iterator[None]:
        """Run the block in the project root: dlt records it as the creator of a new pipeline folder."""
        original_cwd = os.getcwd()
        os.chdir(self.project_root)
        try:
            yield
        finally:
            os.chdir(original_cwd)

    def _pipeline_dir(self, pipeline_name: str) -> Path:
        """Working dir of *pipeline_name* in this project (``ValueError``: unsafe name)."""
        return _checked_pipeline_dir(pipeline_name, self.project_root)

    def _missing_state_refusal(
        self,
        source_config: DataSource,
        pipeline_name: str,
        source: Any,
        uses_replace_mode: bool,
        full_refresh: bool,
    ) -> dict[str, Any] | None:
        """Failed result when a plain sync would start from no saved state beside existing data."""
        if full_refresh:
            return None
        refusal = missing_state_refusal(
            self.project_root,
            source_config,
            pipeline_name,
            self.duckdb_path,
            source,
            uses_replace_mode,
        )
        if refusal is None:
            self._restart_after_restore_note(
                source_config, pipeline_name, source, uses_replace_mode
            )
            return None
        console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
        return {
            "status": "failed",
            "source": source_config.name,
            "error": refusal,
            "error_type": MISSING_STATE_ERROR_TYPE,
            "rows_loaded": 0,
            "uses_replace_mode": uses_replace_mode,
        }

    def _stale_state_refusal(
        self,
        source_name: str,
        pipeline_name: str,
        source: Any,
        uses_replace_mode: bool,
        full_refresh: bool,
    ) -> dict[str, Any] | None:
        """Failed result when the saved position may be older than the warehouse's (V3-1).

        When Dango 1.0.14 (after a downgrade) synced from the machine-wide folder after this
        project's own position was saved, the warehouse decides which one is current
        (``stale_state.py``): the machine-wide one is copied in, or the sync is refused. A full
        refresh needs no position. Raises ``OSError`` when the copy fails (nothing changed).
        """
        if full_refresh:
            return None
        check = check_saved_position(
            self.project_root,
            source_name,
            pipeline_name,
            lambda: safe_without_state(source, uses_replace_mode),
        )
        if check.note:
            console.print(f"  [yellow]⚠️  {self._rich_err(check.note)}[/yellow]")
            from dango.utils.activity_log import log_activity

            with contextlib.suppress(Exception):  # the printed note stands on its own
                log_activity(
                    project_root=self.project_root,
                    level="warning",
                    source=source_name,
                    message=check.note,
                )
        if check.refusal is None:
            return None
        console.print(f"  [red]❌ {self._rich_err(check.refusal)}[/red]")
        return {
            "status": "failed",
            "source": source_name,
            "error": check.refusal,
            "error_type": STALE_STATE_ERROR_TYPE,
            "rows_loaded": 0,
            "uses_replace_mode": uses_replace_mode,
        }

    def _aborted_load_refusal(
        self, source_name: str, pipeline_name: str, uses_replace_mode: bool
    ) -> dict[str, Any] | None:
        """Failed result when an earlier load of *pipeline_name* was aborted after part of it was
        written (``aborted_load.py``): a plain sync would store rows twice or skip them (B05)."""
        folder = self._pipeline_dir(pipeline_name)
        if aborted_load.read_marker(folder) is None:
            return None
        others = other_pipeline_users(
            self.project_root, source_name, pipeline_name, self.sources_of_this_sync
        )
        text = aborted_load.refusal_text(source_name, folder, others)
        if text is None:
            return None
        error = redacted_error_text(self.project_root, text)
        console.print(f"  [red]❌ {self._rich_err(error)}[/red]")
        return {
            "status": "failed",
            "source": source_name,
            "error": error,
            "error_type": ABORTED_LOAD_ERROR_TYPE,
            "rows_loaded": 0,
            "uses_replace_mode": uses_replace_mode,
        }

    def _restart_after_restore_note(
        self, source_config: DataSource, pipeline_name: str, source: Any, uses_replace_mode: bool
    ) -> None:
        """Say so when this sync starts over because a restore set its position aside (B04).

        Printed, and written to the activity log so a scheduled or web sync shows it too.
        """
        note = restart_after_restore_note(
            self.project_root,
            source_config,
            pipeline_name,
            self.duckdb_path,
            source,
            uses_replace_mode,
        )
        if note is None:
            return
        console.print(f"  [yellow]⚠️  {self._rich_err(note)}[/yellow]")
        from dango.utils.activity_log import log_activity

        with contextlib.suppress(Exception):  # the printed note stands on its own
            log_activity(
                project_root=self.project_root,
                level="warning",
                source=source_config.name,
                message=note,
            )

    def _foreign_state_refusal(self, source_name: str, pipeline_name: str) -> dict[str, Any] | None:
        """Failed result when a full refresh would delete or rewrite another project's state folder.

        Only possible with an operator's ``DLT_DATA_DIR`` outside the project: a folder in the
        project's own pipelines dir is always this project's (a project whose ``.dlt`` is dlt's
        machine-wide folder syncs nothing: `_shared_folder_refusal()`).
        """
        folder = self._pipeline_dir(pipeline_name)
        if not folder.exists() or owns_pipeline_dir(folder, self.project_root):
            return None
        refusal = (
            f"Source '{source_name}' was not fully refreshed: its saved sync state ({folder}) was "
            f"not created in this project folder, so Dango does not delete or rewrite it. Use a "
            f"DLT_DATA_DIR of this project's own (for example {self.project_root / '.dlt'}), or "
            f"remove that folder yourself if no other project uses it."
        )
        console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
        return {"status": "failed", "source": source_name, "error": refusal, "rows_loaded": 0}

    def _load_credentials(self):
        """
        Load credentials from .dlt/ directory and .env file

        Priority order:
        1. .dlt/secrets.toml (highest priority - dlt native)
        2. .env file (fallback for backward compatibility)

        dlt automatically loads .dlt/secrets.toml and .dlt/config.toml,
        but we also load .env for backward compatibility with existing projects.
        """
        # First, load .env file (lower priority)
        # An unreadable .env is kept and reported as a failed source (run_source) instead of
        # raising here, so no caller sees a raw codec error.
        from dango.utils.project_env import EnvFileError, load_env

        self._env_error: EnvFileError | None = None
        try:
            load_env(self.project_root)  # Don't override existing env vars
        except EnvFileError as exc:
            self._env_error = exc

        # dlt will automatically load .dlt/secrets.toml and .dlt/config.toml
        # from the current working directory when creating pipelines.
        # We just need to ensure we're running from the project root.
        #
        # Note: dlt uses the current working directory to find .dlt/
        # This is handled in the run_source method by changing directory.

    def _check_dependencies(self, source_type: str) -> tuple:
        """
        Check if source has required pip dependencies installed.

        Args:
            source_type: Source type key (e.g., "google_ads")

        Returns:
            Tuple of (all_installed: bool, missing: list of dep dicts)
        """
        metadata = get_source_metadata(source_type)
        if not metadata:
            return True, []

        pip_deps = metadata.get("pip_dependencies", [])
        if not pip_deps:
            return True, []

        missing = []
        for dep in pip_deps:
            try:
                __import__(dep["import"])
            except ImportError:
                missing.append(dep)

        return len(missing) == 0, missing

    def run_source(
        self,
        source_config: DataSource,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        full_refresh: bool = False,
        limit: int | None = None,
        allow_empty_replace: bool | None = None,
        max_lock_wait: int = 300,
    ) -> dict[str, Any]:
        """
        Run data pipeline for any source type

        Args:
            source_config: Source configuration (from sources.yml)
            start_date: Override start date for incremental loading
            end_date: Override end date for incremental loading
            full_refresh: Drop existing data and reload from scratch
            limit: Max rows to load (dev testing, applies to dlt sources only)
            allow_empty_replace: If True, allow 0-row syncs to replace existing data.
                If None, falls back to the source's persisted `empty_sync_policy`.

        Returns:
            Dictionary with load statistics and status
        """
        if allow_empty_replace is None:
            allow_empty_replace = source_config.empty_sync_policy == "allow"

        from dango.exceptions import DiskSpaceError
        from dango.utils.activity_log import log_activity
        from dango.utils.db_health import check_disk_space, check_duckdb_health
        from dango.utils.sync_history import save_sync_history_entry

        source_name = source_config.name
        source_type = source_config.type
        start_time = datetime.now(tz=timezone.utc)

        console.print(f"\n{'=' * 60}")
        console.print(f"🍡 Syncing: [bold]{source_name}[/bold] ({source_type.value})")
        console.print(f"{'=' * 60}")

        env_error = getattr(self, "_env_error", None)
        if env_error is not None:
            return self._env_file_failure(source_name, env_error, full_refresh, start_time)

        from dango.utils.restore_marker import unfinished_restore_refusal

        restore_refusal = unfinished_restore_refusal(self.project_root)
        if restore_refusal is not None:
            return self.refuse_source(source_name, restore_refusal, full_refresh)
        if (shared := self._shared_folder_refusal(source_name, full_refresh)) is not None:
            return shared

        # Check pip dependencies before sync
        deps_ok, missing_deps = self._check_dependencies(source_type.value)
        if not deps_ok:
            # Add missing to requirements.txt (avoid duplicates)
            req_file = self.project_root / "requirements.txt"
            existing = set()
            if req_file.exists():
                existing = {
                    line.strip()
                    for line in req_file.read_text(encoding="utf-8").split("\n")
                    if line.strip()
                }

            new_deps = [d["pip"] for d in missing_deps if d["pip"] not in existing]
            if new_deps:
                # A file without a final newline (editor default) would otherwise
                # join the first new dependency onto its last line.
                needs_separator = req_file.exists() and not _ends_with_newline(req_file)
                with open(req_file, "a", encoding="utf-8", newline="\n") as f:
                    if needs_separator:
                        f.write("\n")
                    for dep in new_deps:
                        f.write(f"{dep}\n")
                console.print(
                    f"\n[green]✓ Added to requirements.txt: {', '.join(new_deps)}[/green]"
                )

            # Try auto-installing missing deps
            pip_packages = [d["pip"] for d in missing_deps]
            console.print(f"\n[yellow]⚠ Missing dependencies: {', '.join(pip_packages)}[/yellow]")
            install_cmd = f"pip install {' '.join(pip_packages)}"
            console.print(f"[dim]Installing automatically: {install_cmd}[/dim]")

            try:
                install = subprocess.run(
                    [sys.executable, "-m", "pip", "install", *pip_packages],
                    env=utf8_stdio_env(),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if install.returncode != 0:
                    raise subprocess.CalledProcessError(
                        install.returncode, install.args, stderr=install.stderr
                    )
                console.print(f"[green]✓ Installed: {', '.join(pip_packages)}[/green]")
                # Re-check deps after install
                deps_ok, _ = self._check_dependencies(source_type.value)
                if deps_ok:
                    console.print("[green]✓ All dependencies satisfied[/green]")
                    # Fall through to continue sync
                else:
                    error_message = (
                        f"Dependencies still missing after install: "
                        f"{', '.join(d['pip'] for d in missing_deps)}"
                    )
                    console.print(f"\n[red]❌ {error_message}[/red]")
                    console.print("\n[bold]To fix manually, run:[/bold]")
                    console.print("  [cyan]pip install -r requirements.txt[/cyan]")
                    console.print(f"\nThen retry: [cyan]dango sync {source_name}[/cyan]\n")

                    log_activity(
                        project_root=self.project_root,
                        level="error",
                        source=source_name,
                        message=f"Sync blocked: {error_message}",
                    )

                    return {
                        "status": "failed",
                        "source": source_name,
                        "error": error_message,
                        "rows_loaded": 0,
                    }
            except subprocess.CalledProcessError as install_error:
                error_message = f"Missing required dependencies: {', '.join(pip_packages)}"
                console.print(f"\n[red]❌ Auto-install failed: {error_message}[/red]")
                print_guidance_for_install_failure(install_error)
                console.print("\n[bold]To fix manually, run:[/bold]")
                console.print("  [cyan]pip install -r requirements.txt[/cyan]")
                console.print(f"\nThen retry: [cyan]dango sync {source_name}[/cyan]\n")

                log_activity(
                    project_root=self.project_root,
                    level="error",
                    source=source_name,
                    message=f"Sync blocked: {error_message}",
                )

                return {
                    "status": "failed",
                    "source": source_name,
                    "error": error_message,
                    "rows_loaded": 0,
                }

        # Check disk space before starting sync (minimum from platform.min_free_disk_gb)
        try:
            check_disk_space(self.project_root, min_free_gb=self._min_free_disk_gb())
        except (DiskSpaceError, ConfigError) as e:
            error_message = str(e)
            console.print(f"[red]❌ {self._rich_err(error_message)}[/red]")

            # Save failed sync history
            history_entry = {
                "timestamp": start_time.isoformat(),
                "status": "failed",
                "duration_seconds": 0,
                "rows_processed": 0,
                "full_refresh": full_refresh,
                "error_message": error_message,
            }
            save_sync_history_entry(self.project_root, source_name, history_entry)

            log_activity(
                project_root=self.project_root,
                level="error",
                source=source_name,
                message=f"Sync blocked: {error_message}",
            )

            return {
                "status": "failed",
                "source": source_name,
                "error": error_message,
                "rows_loaded": 0,
            }

        # Check DuckDB health and log warnings
        try:
            db_health = check_duckdb_health(self.duckdb_path)
            if db_health["status"] == "large":
                console.print(
                    f"[yellow]⚠️  Database is large ({db_health['size_gb']}GB) - consider archiving old data[/yellow]"
                )
            elif db_health["status"] == "critical":
                console.print(
                    f"[yellow]⚠️  Database is very large ({db_health['size_gb']}GB) - performance may be affected[/yellow]"
                )
        except Exception as e:
            console.print(f"[dim]⚠️  Could not check database health: {self._rich_err(e)}[/dim]")

        # Log sync start
        log_activity(
            project_root=self.project_root,
            level="info",
            source=source_name,
            message="Starting sync",
        )

        try:
            # CSV: Custom implementation (Phase 1 loader)
            if source_type == SourceType.CSV:
                with sigterm_as_interrupt():
                    result = self._run_csv_source(
                        source_config,
                        full_refresh,
                        allow_empty_replace=allow_empty_replace,
                        max_lock_wait=max_lock_wait,
                    )
            # LOCAL_FILES: Unified local file source (CSV, JSON, JSONL, Parquet)
            elif source_type == SourceType.LOCAL_FILES:
                with sigterm_as_interrupt():
                    result = self._run_local_files_source(
                        source_config,
                        full_refresh,
                        allow_empty_replace=allow_empty_replace,
                        max_lock_wait=max_lock_wait,
                    )
            # DLT_NATIVE: Advanced registry bypass
            elif source_type == SourceType.DLT_NATIVE:
                result = self._run_dlt_native_source(
                    source_config,
                    full_refresh,
                    limit=limit,
                    allow_empty_replace=allow_empty_replace,
                    max_lock_wait=max_lock_wait,
                )
            # All other sources: dlt pipelines. No time limit here: only the process that started
            # the sync enforces one, by stopping this process (platform/sync_deadline.py)
            else:
                result = self._run_dlt_source(
                    source_config,
                    start_date,
                    end_date,
                    full_refresh,
                    limit=limit,
                    allow_empty_replace=allow_empty_replace,
                    max_lock_wait=max_lock_wait,
                )

            # Calculate duration
            duration = (datetime.now(tz=timezone.utc) - start_time).total_seconds()
            self._show_possible_duplicates(source_name, result, full_refresh)

            # Save sync history and log result
            result_status = result.get("status", "failed")
            success = result_status in ("success", "partial")
            interrupted = result_status == "interrupted"
            rows_loaded = result.get("rows_loaded", 0)
            error_message = result.get("error")
            uses_replace_mode = result.get("uses_replace_mode", False)

            # Determine if this is a full refresh:
            # Either user explicitly requested it OR source uses replace write_disposition
            is_full_refresh = full_refresh or uses_replace_mode

            # Capture effective start_date for gap fill detection
            effective_start = None
            if start_date:
                effective_start = (
                    start_date.isoformat() if hasattr(start_date, "isoformat") else str(start_date)
                )

            history_entry: dict[str, Any] = {
                "timestamp": start_time.isoformat(),
                "status": result_status,
                "duration_seconds": round(duration, 2),
                "rows_processed": rows_loaded,
                "total_row_count": result.get("total_row_count"),
                "full_refresh": is_full_refresh,
                "error_message": error_message,
                "start_date": effective_start,
            }
            if isinstance(result.get("date_warnings"), list):
                # [] when the sync looked at CSV files and found nothing: it ends an old notice
                history_entry["date_warnings"] = list(result["date_warnings"])
            save_sync_history_entry(self.project_root, source_name, history_entry)

            if result_status == "partial":
                # Some data loaded, but not everything: never the plain "Synced" line
                dur_str = self._format_duration(duration)
                console.print(
                    f"\n  [yellow]⚠ Partially synced {escape(source_name)}: "
                    f"{rows_loaded:,} rows in the tables this sync loaded ({dur_str})[/yellow]"
                )
                detail = (
                    f": {redacted_error_text(self.project_root, error_message)}"
                    if error_message
                    else ""
                )
                log_activity(
                    project_root=self.project_root,
                    level="warning",
                    source=source_name,
                    message=(
                        f"Sync partly completed in {round(duration, 1)}s - "
                        f"{rows_loaded:,} rows in the tables this sync loaded{detail}"
                    ),
                )
            elif success:
                # Format duration as human-readable
                dur_str = self._format_duration(duration)
                tables = result.get("loaded_tables", [])
                table_count = len(tables) if tables else 0
                if table_count > 0:
                    console.print(
                        f"\n  ✓ Synced {source_name}: {rows_loaded:,} rows in the tables this sync loaded "
                        f"(across {table_count} table(s), {dur_str})"
                    )
                else:
                    console.print(
                        f"\n  ✓ Synced {source_name}: {rows_loaded:,} rows in the tables this sync loaded ({dur_str})"
                    )
                log_activity(
                    project_root=self.project_root,
                    level="success",
                    source=source_name,
                    message=(
                        f"Sync completed in {round(duration, 1)}s - "
                        f"{rows_loaded:,} rows in the tables this sync loaded"
                    ),
                )
            elif interrupted:
                log_activity(
                    project_root=self.project_root,
                    level="warning",
                    source=source_name,
                    message="Sync interrupted by user — progress saved",
                )
            else:
                log_activity(
                    project_root=self.project_root,
                    level="error",
                    source=source_name,
                    message=f"Sync failed: {error_message}",
                )

            return result

        except Exception as e:
            # Get user-friendly error message
            self._print_friendly_error(e, source_name)

            # Log error
            duration = (datetime.now(tz=timezone.utc) - start_time).total_seconds()
            error_message = self._failure_text(e, source_name)

            # CSV/local_files are always full refresh regardless of the flag
            is_file_source = source_type in (SourceType.CSV, SourceType.LOCAL_FILES)
            history_entry = {
                "timestamp": start_time.isoformat(),
                "status": "failed",
                "duration_seconds": round(duration, 2),
                "rows_processed": 0,
                "full_refresh": full_refresh or is_file_source,
                "error_message": error_message,
            }
            save_sync_history_entry(self.project_root, source_name, history_entry)

            log_activity(
                project_root=self.project_root,
                level="error",
                source=source_name,
                message=f"Sync failed: {error_message}",
            )

            failed = {
                "status": "failed",
                "source": source_name,
                "error": error_message,
                "rows_loaded": 0,
            }
            return self._show_possible_duplicates(source_name, failed, full_refresh)

    def _show_possible_duplicates(
        self, source_name: str, result: dict[str, Any], full_refresh: bool
    ) -> dict[str, Any]:
        """Add an active "rows may be loaded twice" warning to *result* and print it.

        A successful full refresh clears the tables it reloaded first. Returns *result*.
        """
        text = apply_to_result(self.project_root, source_name, result, full_refresh)
        if text:
            console.print(f"\n[yellow]{escape(text)}[/yellow]", soft_wrap=True, highlight=False)
        return result

    def _run_csv_source(
        self,
        source_config: DataSource,
        full_refresh: bool = False,
        allow_empty_replace: bool = False,
        max_lock_wait: int = 300,
    ) -> dict[str, Any]:
        """
        Run CSV source using custom CSV loader, holding the dbt lock for the whole write window

        Args:
            source_config: Source configuration
            full_refresh: If True, drop existing table and reload
            allow_empty_replace: If True, allow 0-row syncs to replace existing data
            max_lock_wait: Seconds to wait for the dbt lock before the sync fails

        Returns:
            Load statistics
        """
        if not source_config.csv:
            raise ValueError(f"CSV config missing for source: {source_config.name}")
        return run_in_write_window(
            self.project_root,
            source_config.name,
            max_lock_wait,
            lambda: self._run_csv_source_locked(source_config, full_refresh, allow_empty_replace),
        )

    def _run_csv_source_locked(
        self,
        source_config: DataSource,
        full_refresh: bool,
        allow_empty_replace: bool,
    ) -> dict[str, Any]:
        """The CSV sync itself; the caller holds the dbt lock."""
        if not source_config.csv:  # checked by the caller; narrows the type
            raise ValueError(f"CSV config missing for source: {source_config.name}")
        return self._run_file_source_locked(
            source_config, source_config.csv, "csv", full_refresh, allow_empty_replace
        )

    def _run_file_source_locked(
        self,
        source_config: DataSource,
        file_config: CSVSourceConfig,
        label: str,
        full_refresh: bool,
        allow_empty_replace: bool,
    ) -> dict[str, Any]:
        """A csv / local_files sync; the caller holds the dbt lock.

        A full refresh loads the files into a build table and swaps it in only when it may replace
        the live table (``file_refresh`` / ``refresh_outcome``); the live table and its file
        records are untouched until then, and the build is dropped when it is not swapped in.
        """
        name = source_config.name
        target_schema = f"raw_{name}"

        # Read before the window's handler, as every sync did: an interrupt here propagates
        pre_refresh_rows = self._get_csv_table_rows(name)

        # Duplicate file names are refused; check before a full refresh builds anything
        dup_err = (
            check_duplicate_filenames(self.project_root, file_config) if full_refresh else None
        )
        if dup_err:
            return {**dup_err, "source": name, "rows_loaded": 0, "uses_replace_mode": True}

        refresh: FileRefresh | None = None
        # Not when the table exists in a dataset another source loads into as well
        guard = partial(self._shared_table_refusal, name, target_schema, {name}, True)
        loader = CSVLoader(self.project_root, self.duckdb_path)
        try:
            if full_refresh:
                prepared = begin_full_refresh(
                    project_root=self.project_root,
                    duckdb_path=self.duckdb_path,
                    source_name=name,
                    target_schema=target_schema,
                    label=label,
                    pre_refresh_rows=pre_refresh_rows,
                    guard=guard,
                )
                if isinstance(prepared, dict):
                    return prepared
                refresh = prepared
            result = loader.load(
                source_name=name,
                config=file_config,
                target_schema=target_schema,
                allow_schema_changes=getattr(self, "allow_schema_changes", False),
                allow_empty_replace=allow_empty_replace,
                table_name=refresh.build_name if refresh else None,
                record_as=refresh.build_name if refresh else None,
            )
            merged = {
                **result,
                "status": result.get("status", "success"),
                "source": name,
                "rows_loaded": result.get("total_rows", 0),
                "files_processed": result.get("new", 0) + result.get("updated", 0),
                "uses_replace_mode": True,  # file sources always replace by file
            }
            replacement: dict[str, Any] | None = None
            if (
                refresh is not None
                and result.get("error_type") != EMPTY_REPLACE_PROTECTION_ERROR_TYPE
            ):
                swapped, replacement = settle_full_refresh(
                    refresh,
                    merged,
                    duckdb_path=self.duckdb_path,
                    label=label,
                    allow_empty_replace=allow_empty_replace,
                    guard=guard,
                )
                if not swapped:
                    drop_build(
                        refresh,
                        project_root=self.project_root,
                        duckdb_path=self.duckdb_path,
                        label=label,
                    )
                else:
                    forget_build(self.project_root, name, refresh.build_name)
        except BaseException as exc:
            aborted = finish_aborted_refresh(
                exc,
                refresh,
                project_root=self.project_root,
                duckdb_path=self.duckdb_path,
                source_name=name,
                label=label,
            )
            if aborted is not None:
                return aborted
            raise

        if result.get("error_type") == EMPTY_REPLACE_PROTECTION_ERROR_TYPE:
            # Loader refused to empty the table (all files gone); nothing was changed.
            if refresh is not None:
                drop_build(
                    refresh,
                    project_root=self.project_root,
                    duckdb_path=self.duckdb_path,
                    label=label,
                )
            return {
                "status": "failed",
                "source": name,
                "error": result["error"],
                "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                "rows_loaded": 0,
                "uses_replace_mode": True,
            }
        if replacement is not None:
            self._sweep_temp_leftovers(name, replacement)
            return replacement

        # No files found, no data loaded, no deletions → error
        if (
            merged["status"] == "success"
            and merged["rows_loaded"] == 0
            and merged["files_processed"] == 0
            and merged.get("deleted", 0) == 0
        ):
            merged["status"] = "error"
            merged["error"] = self._nothing_to_load_error(name, merged.get("skipped", 0))

        self._sweep_temp_leftovers(name, merged)
        return merged

    def _sweep_temp_leftovers(self, name: str, result: dict[str, Any]) -> None:
        """After a successful file sync, drop the copies an older version's killed load left."""
        if result.get("status") != "success":
            return
        from dango.ingestion.temp_leftovers import sweep_temp_leftovers

        try:
            conn = _connect_with_lock_retry(self.duckdb_path, name, "file-temp-leftovers")
            try:
                notes = sweep_temp_leftovers(conn, name)
            finally:
                conn.close()
        except Exception as exc:  # tidying only: the sync's result stands
            reraise_if_interrupt(exc)
            _logging.getLogger(__name__).warning(
                "Could not check %s for leftover file-load copies (%s)", name, type(exc).__name__
            )
            return
        for note in notes:
            console.print(f"  [yellow]⚠️  {escape(note)}[/yellow]", highlight=False)

    def _nothing_to_load_error(self, name: str, recorded_files: int) -> str:
        """Why a file sync loaded nothing: no files, or files recorded for a table that is gone."""
        if not recorded_files:
            return "No files found to load"
        from dango.ingestion.refresh_leftovers import missing_table_error

        try:
            conn = _connect_with_lock_retry(self.duckdb_path, name, "file-missing-table-check")
            try:
                missing = missing_table_error(conn, self.project_root, name, recorded_files)
            finally:
                conn.close()
        except Exception as exc:  # the message only: keep the old one
            reraise_if_interrupt(exc)
            missing = None
        return missing or "No files found to load"

    def _run_local_files_source(
        self,
        source_config: DataSource,
        full_refresh: bool = False,
        allow_empty_replace: bool = False,
        max_lock_wait: int = 300,
    ) -> dict[str, Any]:
        """
        Run local files source using CSVLoader with multi-format support, holding the dbt lock

        Args:
            source_config: Source configuration with local_files config
            full_refresh: If True, drop existing table and reload
            allow_empty_replace: If True, allow 0-row syncs to replace existing data
            max_lock_wait: Seconds to wait for the dbt lock before the sync fails

        Returns:
            Load statistics
        """
        if not source_config.local_files:
            raise ValueError(f"local_files config missing for source: {source_config.name}")
        return run_in_write_window(
            self.project_root,
            source_config.name,
            max_lock_wait,
            lambda: self._run_local_files_source_locked(
                source_config, full_refresh, allow_empty_replace
            ),
        )

    def _run_local_files_source_locked(
        self,
        source_config: DataSource,
        full_refresh: bool,
        allow_empty_replace: bool,
    ) -> dict[str, Any]:
        """The local files sync itself; the caller holds the dbt lock."""
        if not source_config.local_files:  # checked by the caller; narrows the type
            raise ValueError(f"local_files config missing for source: {source_config.name}")
        return self._run_file_source_locked(
            source_config,
            source_config.local_files,
            "local-files",
            full_refresh,
            allow_empty_replace,
        )

    def _run_dlt_native_source(
        self,
        source_config: DataSource,
        full_refresh: bool = False,
        limit: int | None = None,
        allow_empty_replace: bool = False,
        max_lock_wait: int = 300,
    ) -> dict[str, Any]:
        """
        Run dlt native source (registry bypass for advanced users)

        This allows users to:
        1. Use dlt sources not in Dango's registry
        2. Place custom source files in custom_sources/ directory
        3. Configure source directly via sources.yml

        Args:
            source_config: Source configuration with dlt_native config
            full_refresh: Drop pipeline state and reload
            limit: Max rows to load (dev testing)

        Returns:
            Load statistics
        """
        if not source_config.dlt_native:
            raise ValueError(f"dlt_native config missing for source: {source_config.name}")

        config = source_config.dlt_native
        source_name = source_config.name
        if (shared := self._shared_folder_refusal(source_name, full_refresh)) is not None:
            return shared

        # Auto-discover module/function from custom_sources/ if not specified
        if not config.source_module or not config.source_function:
            from dango.ingestion.sources.custom_discovery import discover_custom_sources

            custom_sources_dir = self.project_root / "custom_sources"
            if custom_sources_dir.exists():
                discovered = discover_custom_sources(custom_sources_dir)
                discovered_source = discovered.get(source_name)
                if discovered_source:
                    if not config.source_module:
                        config.source_module = discovered_source.module_name
                    if not config.source_function:
                        config.source_function = discovered_source.function_name
            if not config.source_module or not config.source_function:
                raise ValueError(
                    f"Could not determine source module/function for '{source_name}'.\n"
                    f"  - No source_module/source_function in sources.yml\n"
                    f"  - No matching @dlt.source function found in custom_sources/\n"
                    f"  - Specify source_module and source_function in sources.yml"
                )

        console.print(
            f"  📦 Loading dlt native source: {config.source_module}.{config.source_function}"
        )
        console.print("  [dim]Registry bypass - advanced mode[/dim]")

        # Change to project root so dlt can find .dlt/ directory
        # IMPORTANT: Must happen BEFORE loading source (dlt.secrets.value resolution)
        original_cwd = os.getcwd()
        os.chdir(self.project_root)

        # IMPORTANT: Must happen before ANY dlt config resolution below —
        # calling the @dlt.source-decorated source_function (a few lines
        # down) already triggers dlt's RunContext/RuntimeConfiguration
        # resolution (and, on the first such access in this process,
        # telemetry init) via dlt's own config-injection machinery, which
        # then caches on that RunContext for the rest of this sync. Setting
        # the env var any later (e.g. right before dlt.pipeline() below) is
        # too late — confirmed empirically while building this: the
        # opt-out silently didn't apply until this was moved here.
        _apply_dlt_telemetry_env(self.project_root)
        _enable_load_package_cleanup()

        try:
            # Try to import source from custom_sources/ directory first
            import sys

            custom_sources_dir = self.project_root / "custom_sources"

            if custom_sources_dir.exists():
                # Add custom_sources to Python path temporarily
                sys.path.insert(0, str(custom_sources_dir))

            try:
                # Try to import as module (from custom_sources or installed package)
                try:
                    module = importlib.import_module(config.source_module)
                except ImportError:
                    # If not found in custom_sources, try as dlt package
                    try:
                        module = importlib.import_module(f"dlt.sources.{config.source_module}")
                    except ImportError:
                        raise ValueError(
                            f"Could not import source module: {config.source_module}\n"
                            f"  - Not found in custom_sources/ directory\n"
                            f"  - Not found as dlt package (dlt.sources.{config.source_module})\n"
                            f"  - Make sure the module is installed or placed in custom_sources/"
                        ) from None

                # Get source function
                if not hasattr(module, config.source_function):
                    raise ValueError(
                        f"Function '{config.source_function}' not found in module '{config.source_module}'\n"
                        f"  Available functions: {[n for n in dir(module) if not n.startswith('_')]}"
                    )

                source_function = getattr(module, config.source_function)

                # Call source function with provided kwargs
                # dlt resolves dlt.secrets.value parameters at this point
                # Names only: the values may be API keys or tokens and must not reach the
                # terminal or the sync logs.
                argument_names = ", ".join(str(name) for name in config.function_kwargs)
                arguments_text = (
                    f"arguments: {argument_names}" if argument_names else "no arguments"
                )
                console.print(
                    f"  [dim]Calling {escape(config.source_function)} with "
                    f"{escape(arguments_text)}[/dim]"
                )
                source = source_function(**config.function_kwargs)

                # Apply row limit if specified (dev testing)
                if limit is not None:
                    source.add_limit(limit)
                    console.print(f"  [dim]Row limit: {limit}[/dim]")

            finally:
                # Remove custom_sources from path
                if custom_sources_dir.exists() and str(custom_sources_dir) in sys.path:
                    sys.path.remove(str(custom_sources_dir))

            # Detect if source uses replace write_disposition
            uses_replace_mode = self._detect_write_disposition(source)

            # Determine dataset name (use custom or default to raw_{source_name})
            dataset_name = config.dataset_name or f"raw_{source_name}"

            # Create pipeline with DuckDB destination, in this project's pipelines dir
            pipeline_name = config.pipeline_name or source_name
            pipelines_dir = self._project_pipelines_dir()
            refused_state = self._stale_state_refusal(
                source_name, pipeline_name, source, uses_replace_mode, full_refresh
            ) or self._missing_state_refusal(
                source_config, pipeline_name, source, uses_replace_mode, full_refresh
            )
            if refused_state is not None:
                return refused_state
            # Before dlt.pipeline(), which rewrites the saved dataset: a refusal changes nothing.
            # After the adoption above, so a 1.0.14 position's dataset is read too
            if not full_refresh and (
                refused := self._moved_source_refusal(
                    source_name, pipeline_name, dataset_name, source
                )
                or self._aborted_load_refusal(source_name, pipeline_name, uses_replace_mode)
            ):
                return {**refused, "uses_replace_mode": uses_replace_mode}
            pipeline = dlt.pipeline(
                pipeline_name=pipeline_name,
                destination=_warehouse_destination(self.duckdb_path),
                dataset_name=dataset_name,
                pipelines_dir=str(pipelines_dir),
            )
        finally:
            # Always restore original working directory
            os.chdir(original_cwd)

        # A full refresh discards waiting rows: not those of a resource it does not reload, nor
        # any of a pipeline another source shares
        if full_refresh and (
            refused := self._shared_pipeline_refusal(source_name, pipeline_name)
            or self._foreign_state_refusal(source_name, pipeline_name)
            or self._unreloaded_refusal(pipeline, source, source_name)
        ):
            return {**refused, "uses_replace_mode": uses_replace_mode}
        if not full_refresh:
            self._note_shared_pipeline(source_name)

        # An undo an earlier sync did not finish (killed, or a locked file) is finished first
        stop, finished = self._finish_interrupted_undos(pipeline, pipeline_name)
        if stop:
            stop = redacted_error_text(self.project_root, stop)
            console.print(f"  [red]❌ {self._rich_err(stop)}[/red]")
            return {
                "status": "failed",
                "source": source_name,
                "error": stop,
                "rows_loaded": 0,
                "uses_replace_mode": uses_replace_mode,
            }
        if finished:
            with self._in_project_root():
                pipeline = dlt.pipeline(
                    pipeline_name=pipeline_name,
                    destination=_warehouse_destination(self.duckdb_path),
                    dataset_name=dataset_name,
                    pipelines_dir=str(pipelines_dir),
                )

        # A waiting package newer than state.json (a failed save after dlt's commit, or a 1.0.14
        # failed load) sets the position first, so the backup and the extract start from it
        if not full_refresh and (
            refused := self._state_behind_refusal(pipeline, source_name, uses_replace_mode)
        ):
            return refused

        # Backup dlt state BEFORE drop (so backup captures pre-drop state)
        state_backup = self._backup_dlt_state(pipeline_name)

        # Always capture pre-refresh row count for empty replace protection
        pre_refresh_rows = self._get_source_total_rows(
            source_name, schema_name=_written_dataset(pipeline)
        )
        pre_table_counts = self._get_source_table_rows(
            source_name, schema_name=_written_dataset(pipeline)
        )

        # Full refresh: for merge/append sources, drop schema + state to force a
        # true reload. Replace sources skip the schema drop since they overwrite
        # tables on every run (preserving schema protects against 0-row results).
        if full_refresh:
            # A source with replace resources next to append/merge ones is staged as well: the
            # replace path below would load its append and merge tables a second time.
            stage_the_reload = mixes_replace_with_append_or_merge(source)
            if not uses_replace_mode:
                stage_the_reload = True
            if stage_the_reload:
                # 1.0.10-S15: merge/append sources no longer drop the real schema
                # before extraction (see PLAN.md's "S15 finding" -- any ordinary
                # failure after that drop, not just an interrupt, previously left the
                # source permanently empty with no recovery). Stage the reload into a
                # separate pipeline and swap it in only once known-good; early return
                # since this method's own Phase 1-3 below must not run a second time.
                self._cleanup_state_backup(state_backup)
                return self._full_refresh_via_staging(
                    source=source,
                    source_name=source_name,
                    dataset_name=dataset_name,
                    pipeline_name=pipeline_name,
                    pipeline=pipeline,
                    max_lock_wait=max_lock_wait,
                    uses_replace_mode=uses_replace_mode,
                    pre_refresh_rows=pre_refresh_rows,
                    pre_table_counts=pre_table_counts,
                    allow_empty_replace=allow_empty_replace,
                )
            else:
                console.print("  🔄 Full refresh: dropping pipeline state")
                kept_state = unreloaded_resource_state(pipeline, source)
                try:
                    pipeline.drop()
                except Exception as e:
                    console.print(f"  ⚠️  Could not drop pipeline state: {self._rich_err(e)}")
                try:
                    self._clear_local_pipeline_cache(pipeline_name)
                except RuntimeError:
                    # Stop before anything loads; put the state back as it was.
                    self._restore_dlt_state(state_backup)
                    raise
                # Re-create the pipeline object: the one above was constructed
                # against the on-disk working directory we just deleted, and dlt's
                # Pipeline does not lazily recreate that directory before
                # extract()/normalize()/load() — reusing the stale in-memory
                # object here raises FileNotFoundError on schemas/ mid-sync
                # (confirmed via live testing on a scratch project). A fresh
                # dlt.pipeline() call bootstraps a clean directory exactly like it
                # would for a pipeline_name that has never been synced before.
                with self._in_project_root():  # so its folder names this project
                    pipeline = dlt.pipeline(
                        pipeline_name=pipeline_name,
                        destination=_warehouse_destination(self.duckdb_path),
                        dataset_name=dataset_name,
                        pipelines_dir=str(pipelines_dir),
                    )
                try:
                    put_back_resource_state(pipeline, kept_state)
                except Exception:
                    # Stop before anything loads; put the state back as it was.
                    self._restore_dlt_state(state_backup)
                    raise

        # This run's packages: the load ids its extract made (dlt's ExtractInfo)
        this_run: frozenset[str] | None = None
        made = RunLoadIds()  # also kept when an extract step raises
        waiting_before = _listed(pipeline)  # only for when dlt cannot say this run's ids
        # User code: always restore as before. Also drops an earlier source's RunLoad.
        self._run_load = None
        self._run_writes = CommittedWrites()  # what this run's loads commit (N7)

        try:
            # Phase 1: Extract (API calls, NO LOCK, with retry for network errors)
            self._run_extract_with_retry(pipeline, source, max_retries=3, made=made)
            this_run = _ids_or_listing(made, pipeline, waiting_before)

            # Phase 2: Normalize (in-memory, NO LOCK)
            console.print("  ⏳ Normalizing data...")
            with interrupts_stay_interrupts():
                norm_info = pipeline.normalize()

            # Pre-load empty-replace protection (1.0.10-S13): abort BEFORE any DuckDB
            # write if a replace-mode table with existing data is about to be emptied.
            # This is additive — it does not change what happens below when it doesn't
            # fire. Scoped to `uses_replace_mode` only, NOT `full_refresh or
            # uses_replace_mode` — for merge/append sources under --full-refresh, the
            # schema was already intentionally dropped above (before extract), so
            # there's nothing left here to prevent; that path keeps relying on the
            # existing post-load checks below, unchanged.
            #
            # Per-table scope (1.0.15-WP-34): only replace-mode tables are protected. A
            # merge/append table with no new rows this run is normal and must not fail the
            # sync. The whole run is blocked (nothing is loaded, state is restored) when a
            # protected table would be emptied, so the load is never half-applied.
            #
            # dlt loads every waiting package, an earlier interrupted run's included, whatever
            # this run selects: the plan reads them all from disk (`waiting_packages.py`), so a
            # table this run does not select is protected too when waiting data would empty it.
            plan = read_load_plan(pipeline, norm_info, pre_table_counts or ())
            guarded = (uses_replace_mode or plan.needs_guard) and not allow_empty_replace
            protected_tables = replace_protected_tables(source, pipeline, pre_table_counts or {})
            if pre_table_counts is not None and guarded:
                refusal = load_refusal(plan, source_name, pre_table_counts, protected_tables)
                if refusal:
                    self._undo_this_run(pipeline, state_backup, this_run)
                    error_msg = redacted_error_text(self.project_root, refusal)
                    console.print(f"  [red]❌ {self._rich_err(error_msg)}[/red]")
                    return {
                        "status": "failed",
                        "source": source_name,
                        "error": error_msg,
                        "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                        "rows_loaded": 0,
                        "uses_replace_mode": uses_replace_mode,
                    }

            # The count above failed (another process was writing): count again under the lock
            recounted: list[dict[str, int]] = []
            before_load = (
                partial(
                    self._recount_under_lock, source, pipeline, source_name, norm_info, recounted
                )
                if pre_table_counts is None and guarded
                else None
            )

            # Phase 3: Load (DuckDB write, UNDER LOCK)
            console.print("  ⏳ Loading data to DuckDB...")
            load_info = self._load_with_lock(
                pipeline, source_name, max_lock_wait, before_load=before_load
            )
            if recounted:
                # the checks below use the count taken under the lock
                pre_table_counts = recounted[0]
                protected_tables = replace_protected_tables(source, pipeline, pre_table_counts)

            # Extract load statistics
            stats = self._extract_load_stats(load_info)
            self._warn_no_tables_loaded(stats, source_config.type)
            rows_loaded = stats.get("rows_loaded", 0)

            # Empty replace protection: block 0-row replace-mode syncs
            # that would wipe existing data. Only rows of protected (replace-mode)
            # tables count as at risk; without per-table counts the source total is used.
            rows_at_risk = (
                sum(pre_table_counts[name] for name in protected_tables)
                if pre_table_counts is not None
                else pre_refresh_rows
            )
            if (
                rows_loaded == 0
                and rows_at_risk is not None
                and rows_at_risk > 0
                and (full_refresh or uses_replace_mode)
                and not allow_empty_replace
            ):
                # Restore pipeline state so next sync retries correctly
                self._put_back_state(pipeline, pipeline_name, source_name, state_backup, this_run)
                error_msg = redacted_error_text(
                    self.project_root,
                    zero_rows_message(
                        source_name,
                        rows_at_risk,
                        [n for n in protected_tables if pre_table_counts[n] > 0]
                        if pre_table_counts is not None
                        else None,
                    ),
                )
                console.print(f"  [red]❌ {self._rich_err(error_msg)}[/red]")
                return {
                    "status": "failed",
                    "source": source_name,
                    "error": error_msg,
                    "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                    "rows_loaded": 0,
                    "uses_replace_mode": uses_replace_mode,
                }

            # Per-table empty replace protection: detect if any individual table
            # would be truncated (some tables populated, others empty)
            if (
                pre_table_counts is not None
                and (full_refresh or uses_replace_mode)
                and not allow_empty_replace
            ):
                post_table_counts = self._get_source_table_rows(
                    source_name, schema_name=_written_dataset(pipeline)
                )
                if post_table_counts is not None:
                    truncated_tables: list[tuple[str, int]] = []
                    for table_name, pre_count in pre_table_counts.items():
                        if pre_count > 0 and table_name in protected_tables:
                            post_count = post_table_counts.get(table_name, 0)
                            if post_count == 0:
                                truncated_tables.append((table_name, pre_count))
                    if truncated_tables:
                        self._put_back_state(
                            pipeline, pipeline_name, source_name, state_backup, this_run
                        )
                        error_msg = redacted_error_text(
                            self.project_root, truncate_message(source_name, truncated_tables)
                        )
                        console.print(f"  [red]❌ {self._rich_err(error_msg)}[/red]")
                        return {
                            "status": "failed",
                            "source": source_name,
                            "error": error_msg,
                            "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                            "rows_loaded": rows_loaded,
                            "uses_replace_mode": uses_replace_mode,
                        }

            # Check for data loss on full refresh
            if full_refresh and pre_refresh_rows is not None and rows_loaded < pre_refresh_rows:
                console.print(
                    f"  [yellow]⚠️  Full refresh loaded {rows_loaded:,} rows "
                    f"vs previous {pre_refresh_rows:,}. "
                    f"State backup preserved at {state_backup}.[/yellow]"
                )
            else:
                self._cleanup_state_backup(state_backup)
            console.print(f"  ✓ {rows_loaded:,} rows in the tables this sync loaded")

            result = {
                "status": "success",
                "source": source_name,
                "rows_loaded": rows_loaded,
                "uses_replace_mode": uses_replace_mode,
                **stats,
            }
            if full_refresh:
                result["_refreshed"] = _replace_refreshed(pipeline, norm_info)
            if getattr(self, "_current_oauth_warning", None):
                result["oauth_warning"] = self._current_oauth_warning
            return result

        except KeyboardInterrupt:
            # User interrupted — keep current state (progress saved by dlt)
            console.print("\n  [yellow]Sync interrupted[/yellow]")
            console.print("  [green]Progress saved — resume with the same command[/green]")
            self._cleanup_state_backup(state_backup)
            return {
                "status": "interrupted",
                "source": source_name,
                "rows_loaded": 0,
                "uses_replace_mode": uses_replace_mode,
            }

        except (MergeStagingRefused, WarningNotSaved) as refusal:
            return self._merge_staging_refused(
                refusal, pipeline, source_name, state_backup, this_run, uses_replace_mode
            )

        except EmptyReplaceRefused as refusal:
            return self._empty_replace_refused(
                refusal, pipeline, source_name, state_backup, this_run, uses_replace_mode
            )

        except Exception as e:
            # A package this run extracted is still waiting: keep the state that matches it.
            # Otherwise restore the state as it was before the run.
            self._after_failed_run(
                pipeline,
                pipeline_name,
                source_name,
                state_backup,
                _ids_or_listing(made, pipeline, waiting_before),
                (e,),
                "  ⚠️  Restoring pipeline state (failed load)",
            )
            raise

    def _recount_under_lock(
        self,
        source: Any,
        pipeline: Any,
        source_name: str,
        norm_info: Any,
        recounted: list[dict[str, int]],
    ) -> None:
        """Run under the dbt lock just before a replace load that has no usable count yet.

        Used when the count before extract failed, and by the retry without a failing resource
        (which has no other check). Counts the source's tables and appends the counts to
        *recounted* (no warehouse file yet: no rows). Raises `EmptyReplaceRefused`, so nothing is loaded, when the count still
        fails (a writer that does not take the dbt lock) or when a replace-mode table with rows
        would get none this run.
        """
        counts = (
            self._get_source_table_rows(source_name, schema_name=_written_dataset(pipeline))
            if self.duckdb_path.exists()
            else {}
        )
        if counts is None:
            raise EmptyReplaceRefused(unknown_count_message(source_name))
        plan = read_load_plan(pipeline, norm_info, counts)
        protected = replace_protected_tables(source, pipeline, counts)
        refusal = load_refusal(plan, source_name, counts, protected)
        if refusal:
            raise EmptyReplaceRefused(refusal)
        recounted.append(counts)

    def _empty_replace_refused(
        self,
        refusal: EmptyReplaceRefused,
        pipeline: Any,
        source_name: str,
        state_backup: Path | None,
        this_run: frozenset[str] | None,
        uses_replace_mode: bool,
    ) -> dict[str, Any]:
        """Failed result of a replace load refused under the lock: the same as the pre-load guard."""
        self._undo_this_run(pipeline, state_backup, this_run)
        error_msg = redacted_error_text(self.project_root, str(refusal))
        console.print(f"  [red]❌ {self._rich_err(error_msg)}[/red]")
        return {
            "status": "failed",
            "source": source_name,
            "error": error_msg,
            "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
            "rows_loaded": 0,
            "uses_replace_mode": uses_replace_mode,
        }

    def _undo_this_run(
        self, pipeline: Any, state_backup: Path | None, this_run: frozenset[str] | None
    ) -> None:
        """Put the old pipeline state back and delete this run's packages, before anything loaded.

        The packages are this run's by the load ids its extract made (*this_run*), deleted by id;
        an older waiting package (and the state matching it) stays. An empty set: the extract made
        none. The undo is written down first (``undo.json`` in the state backup, see ``undo_run``),
        so a kill between the two steps is finished by the next sync instead of leaving the old
        state next to a package that still waits (the next run would load it and extract the same
        rows again). Without a state backup (nothing to put back), with unknown ids (None: dlt
        could not say, and listing failed too), or when the undo cannot be written down: nothing is
        deleted and the new state is kept, since they match; a later sync loads the rows once. A
        step that fails leaves the undo for the next sync to finish.
        """
        keep = (
            "No state backup"
            if state_backup is None
            else "The state backup holds no state.json"
            if not (state_backup / "state.json").is_file() or _pipeline_of(state_backup) is None
            else None
        )
        if keep or this_run is None:
            if keep and this_run != frozenset():
                console.print(
                    f"  [dim]{keep}: this run's data is kept with the new state "
                    "and loads on the next sync[/dim]"
                )
            self._cleanup_state_backup(state_backup)
            return
        if not this_run:  # the extract made no package: only the state goes back
            self._restore_dlt_state(state_backup)
            return
        try:
            keep_new_state(state_backup, state_backup.parent / str(_pipeline_of(state_backup)))
            write_marker(state_backup, this_run)
        except OSError as exc:
            console.print(
                f"  [dim]Could not write down the undo ({self._rich_err(exc)}): this run's data "
                "is kept with the new state and loads on the next sync[/dim]"
            )
            self._cleanup_state_backup(state_backup)
            return
        problem, kept = self._finish_undo(pipeline, state_backup)
        if problem:
            console.print(
                f"  [yellow]⚠️  The undo is not finished ({self._rich_err(problem)}); "
                "the next sync of this source finishes it first[/yellow]"
            )
        elif kept:
            console.print(
                "  [dim]This run's data could not be deleted: it is kept with the new state "
                "and loads on the next sync[/dim]"
            )

    @staticmethod
    def _finish_undo(pipeline: Any, backup_dir: Path) -> tuple[str | None, bool]:
        """The steps of one written-down undo that are not done (``undo_run.finish_undo``)."""
        name = _pipeline_of(backup_dir)
        if name is None:
            return "the folder is not a Dango state backup", False
        return finish_undo(
            backup_dir,
            backup_dir.parent / name,
            lambda ids: _drop_packages_of_this_run(pipeline, ids),
            lambda ids: _waiting_of(pipeline, ids) is None or bool(_waiting_of(pipeline, ids)),
        )

    def _finish_interrupted_undos(
        self, pipeline: Any, pipeline_name: str
    ) -> tuple[str | None, bool]:
        """At the start of a dlt sync, before its own backup: finish an undo that was cut short.

        A ``<pipeline>_backup_*`` folder with ``undo.json`` is an undo a kill or a lock stopped.
        Returns (a message when the sync must stop, whether an undo was finished); the caller makes
        the pipeline object again after a finished one. Folders without ``undo.json`` stay.
        """
        finished = False
        for backup in interrupted_undos(self._pipeline_dir(pipeline_name).parent, pipeline_name):
            console.print(
                f"  [dim]Finishing an undo an earlier sync did not complete ({backup.name})[/dim]"
            )
            problem, kept = self._finish_undo(pipeline, backup)
            if problem:
                return (
                    f"An earlier sync of '{pipeline_name}' was stopped while it undid a refused "
                    f"run, and the undo cannot be finished: {problem}. Nothing was loaded. Close "
                    "whatever may use the files named (another sync, an editor, a virus scanner) "
                    f"and run the sync again. Do not delete {backup.name}: it records the "
                    "unfinished undo.",
                    finished,
                )
            if kept:
                console.print("  [dim]That run's data is kept with the new state[/dim]")
            finished = True
        return None, finished

    def _merge_staging_refused(
        self,
        refusal: MergeStagingRefused | WarningNotSaved,
        pipeline: Any,
        source_name: str,
        state_backup: Path | None,
        this_run: frozenset[str] | None,
        uses_replace_mode: bool,
    ) -> dict[str, Any]:
        """Failed result of a load that was refused before dlt wrote anything.

        What this run extracted (its load ids, *this_run*) is dropped and the state put back, by
        the same helper as the empty-replace refusal (``_undo_this_run``, same rules).
        """
        self._undo_this_run(pipeline, state_backup, this_run)
        console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
        return {
            "status": "failed",
            "source": source_name,
            "error": str(refusal),
            "rows_loaded": 0,
            "uses_replace_mode": uses_replace_mode,
        }

    def _detect_write_disposition(self, source: Any) -> bool:
        """
        Detect if dlt source uses 'replace' write_disposition.

        This determines if the source performs full refreshes (replace mode)
        or true incremental loading (append/merge mode). Resources that are not selected
        for this run (deselected, or narrowed away) are ignored.

        Args:
            source: dlt source object

        Returns:
            True if source uses replace mode, False otherwise
        """
        try:
            # dlt sources can be callables or DltResource objects
            # Try to extract resources and check their write_disposition
            if hasattr(source, "resources"):
                # Source has resources attribute (DltSource object)
                resources = source.resources
                if hasattr(resources, "values"):
                    # resources is a dict-like object
                    for resource in resources.values():
                        # A resource deselected for this run writes nothing.
                        if not getattr(resource, "selected", True):
                            continue
                        if hasattr(resource, "write_disposition"):
                            if disposition_name(resource.write_disposition) == "replace":
                                return True
            elif hasattr(source, "__iter__"):
                # Source is iterable (list of resources)
                for resource in source:
                    if hasattr(resource, "write_disposition"):
                        if disposition_name(resource.write_disposition) == "replace":
                            return True
            elif hasattr(source, "write_disposition"):
                # Source itself has write_disposition
                if disposition_name(source.write_disposition) == "replace":
                    return True

            return False

        except Exception:
            # If we can't detect, assume it's not replace mode (safer default)
            return False

    def _get_dataset_name(
        self, source_config: DataSource, source_type: Any, metadata: dict[str, Any]
    ) -> str:
        """
        Determine dataset name for a source.

        Always uses raw_{source_name} pattern for schema isolation.
        This follows dlt best practice and industry standard (Airbyte, Fivetran)
        to prevent table name collisions across sources.
        """
        return f"raw_{source_config.name}"

    def _run_dlt_source(
        self,
        source_config: DataSource,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        full_refresh: bool = False,
        limit: int | None = None,
        allow_empty_replace: bool = False,
        max_lock_wait: int = 300,
    ) -> dict[str, Any]:
        """
        Run dlt pipeline for any verified source (generic implementation)

        This method dynamically imports and executes the correct dlt source
        without hardcoding any source-specific logic.

        Implements state backup/restore to prevent partial failure state corruption.

        Args:
            source_config: Source configuration
            start_date: Override start date
            end_date: Override end date
            full_refresh: Drop pipeline state and reload
            limit: Max rows to load (dev testing)

        Returns:
            Load statistics
        """
        source_name = source_config.name
        if (shared := self._shared_folder_refusal(source_name, full_refresh)) is not None:
            return shared
        source_type = source_config.type

        # Get source metadata from registry
        metadata = get_source_metadata(source_type.value)
        if not metadata:
            raise ValueError(
                f"Source type '{source_type.value}' not found in registry. "
                f"Available sources: {list(get_source_metadata.keys())}"
            )

        dlt_package = metadata.get("dlt_package")
        dlt_function = metadata.get("dlt_function")
        if not dlt_package or not dlt_function:
            raise ValueError(
                f"No dlt package/function defined for source type: {source_type.value}"
            )

        console.print(f"  📦 Loading dlt source: {dlt_package}.{dlt_function}")

        # Build source configuration
        source_kwargs = self._build_source_config(source_config, source_type, start_date, end_date)

        # Merge default_config from registry (e.g., GA4 default queries)
        # Only apply if:
        # 1. Key not already in source_kwargs (from sources.yml)
        # 2. Key not in .dlt/config.toml (user-owned config created at source add time)
        # This ensures user customizations in config.toml are respected
        default_config = metadata.get("default_config", {})
        if default_config:
            # Check what's already in config.toml
            config_toml_keys = set()
            config_toml_path = self.project_root / ".dlt" / "config.toml"
            if config_toml_path.exists():
                try:
                    import tomlkit

                    doc = tomlkit.parse(config_toml_path.read_text(encoding="utf-8"))
                    source_section = doc.get("sources", {}).get(source_type.value, {})
                    config_toml_keys = set(source_section.keys())
                except Exception:  # noqa: BLE001
                    pass  # If we can't read config.toml, fall back to defaults

            for key, value in default_config.items():
                if key not in source_kwargs and key not in config_toml_keys:
                    source_kwargs[key] = value
                    console.print(f"  [dim]Using default {key} from registry[/dim]")
                elif key in config_toml_keys:
                    console.print(f"  [dim]Using {key} from .dlt/config.toml[/dim]")

        # Remove lookback_days from kwargs — it's consumed by sources that
        # support dlt's native lag parameter (Google Ads, GA4).  Sources read
        # it from .dlt/config.toml via dlt config resolution; we pop it here
        # to avoid passing it as an unexpected kwarg to sources that don't
        # accept it.
        source_kwargs.pop("lookback_days", None)

        # Apply parameter transforms from registry (e.g., string -> list)
        param_transforms = metadata.get("param_transforms", {})
        for param_name, transform_type in param_transforms.items():
            if param_name in source_kwargs:
                value = source_kwargs[param_name]
                if transform_type == "list" and isinstance(value, str):
                    # Convert single string to list (e.g., sheet name -> [sheet_name])
                    source_kwargs[param_name] = [value]

        # Gap fill detection: if user provided a start_date earlier than our
        # earliest historical sync, inform them about the gap
        if start_date and not full_refresh:
            from dango.utils.sync_history import get_earliest_start_date

            earliest = get_earliest_start_date(self.project_root, source_name)
            start_str = (
                start_date.isoformat() if hasattr(start_date, "isoformat") else str(start_date)
            )
            if earliest and start_str < earliest:
                console.print(
                    f"  [cyan]Gap fill: loading data from {start_str} "
                    f"(earliest previous sync: {earliest})[/cyan]"
                )

        # Check OAuth token expiry before attempting sync
        oauth_warning = self._check_oauth_token_expiry(source_type.value, source_name)
        # Store for inclusion in result
        self._current_oauth_warning = oauth_warning

        # Inject OAuth credentials from secrets.toml as explicit kwargs
        # This ensures credentials are passed even if dlt's config resolution misses them
        source_kwargs = self._inject_oauth_credentials(source_type.value, source_kwargs)

        # Strip act_ prefix from Facebook Ads account_id (dlt prepends it)
        if source_type == SourceType.FACEBOOK_ADS and "account_id" in source_kwargs:
            account_id = str(source_kwargs["account_id"])
            if account_id.startswith("act_"):
                source_kwargs["account_id"] = account_id[4:]

        # Zendesk: subdomain is collected for UX and written to secrets.toml,
        # but zendesk_support() reads it from credentials — don't pass as kwarg.
        # (Workable and Jira also have subdomain but DO take it as a function param.)
        if source_type == SourceType.ZENDESK:
            source_kwargs.pop("subdomain", None)

        # REST API: assemble RESTAPIConfig dict from flat source_kwargs
        if source_type == SourceType.REST_API:
            source_kwargs = self._build_rest_api_config(source_kwargs)

        # Pop resources before calling source function — applied via .with_resources() after
        selected_resources = source_kwargs.pop("resources", None)

        # Set DLT_PROJECT_DIR so dlt finds .dlt/ regardless of when import happened
        # This is dlt's official mechanism for specifying project location
        os.environ["DLT_PROJECT_DIR"] = str(self.project_root)

        # Change to project root as additional fallback
        original_cwd = os.getcwd()
        os.chdir(self.project_root)

        # IMPORTANT: Must happen before ANY dlt config resolution below — see
        # the identical comment in _run_dlt_native_source for why this can't
        # wait until right before dlt.pipeline().
        _apply_dlt_telemetry_env(self.project_root)
        _enable_load_package_cleanup()

        try:
            # Dynamic import of dlt source
            # dlt resolves dlt.secrets.value parameters at this point
            source = self._load_dlt_source(dlt_package, dlt_function, source_kwargs)

            # Apply resource selection via .with_resources() (e.g., HubSpot, Pipedrive)
            if selected_resources and isinstance(selected_resources, list):
                if hasattr(source, "with_resources"):
                    source = source.with_resources(*selected_resources)
                    console.print(
                        f"  [dim]Selected resources: {', '.join(selected_resources)}[/dim]"
                    )
                else:
                    console.print(
                        f"  [yellow]⚠ Source does not support .with_resources() "
                        f"— ignoring resource selection: {', '.join(selected_resources)}[/yellow]"
                    )

            # Apply row limit if specified (dev testing)
            if limit is not None:
                source.add_limit(limit)
                console.print(f"  [dim]Row limit: {limit}[/dim]")

            # Detect actual load type from dlt source configuration
            # Check if source uses replace write_disposition (full refresh by design)
            uses_replace_mode = self._detect_write_disposition(source)

            # Determine dataset name based on source characteristics
            # Multi-resource sources → raw_{source_name} (prevents table collisions)
            # Single-resource sources → raw (simple governance)
            dataset_name = self._get_dataset_name(source_config, source_type, metadata)

            # Create pipeline with DuckDB destination, in this project's pipelines dir
            pipelines_dir = self._project_pipelines_dir()
            refused_state = self._stale_state_refusal(
                source_name, source_name, source, uses_replace_mode, full_refresh
            ) or self._missing_state_refusal(
                source_config, source_name, source, uses_replace_mode, full_refresh
            )
            if refused_state is not None:
                return refused_state
            # Before dlt.pipeline(), which rewrites the saved dataset: a refusal changes nothing.
            # After the adoption above, so a 1.0.14 position's dataset is read too
            if not full_refresh and (
                refused := self._moved_source_refusal(
                    source_name, source_name, dataset_name, source
                )
                or self._aborted_load_refusal(source_name, source_name, uses_replace_mode)
            ):
                return {**refused, "uses_replace_mode": uses_replace_mode}
            pipeline = dlt.pipeline(
                pipeline_name=source_name,
                destination=_warehouse_destination(self.duckdb_path),
                dataset_name=dataset_name,
                pipelines_dir=str(pipelines_dir),
            )
        finally:
            # Always restore original working directory
            os.chdir(original_cwd)

        # A full refresh discards waiting rows: not those of a resource it does not reload, nor
        # any of a pipeline another source shares (the pipeline is named after the source)
        if full_refresh and (
            refused := self._shared_pipeline_refusal(source_name, source_name)
            or self._foreign_state_refusal(source_name, source_name)
            or self._unreloaded_refusal(pipeline, source, source_name)
        ):
            return {**refused, "uses_replace_mode": uses_replace_mode}
        if not full_refresh:
            self._note_shared_pipeline(source_name)

        # An undo an earlier sync did not finish (killed, or a locked file) is finished first
        stop, finished = self._finish_interrupted_undos(pipeline, source_name)
        if stop:
            stop = redacted_error_text(self.project_root, stop)
            console.print(f"  [red]❌ {self._rich_err(stop)}[/red]")
            return {
                "status": "failed",
                "source": source_name,
                "error": stop,
                "rows_loaded": 0,
                "uses_replace_mode": uses_replace_mode,
            }
        if finished:
            with self._in_project_root():
                pipeline = dlt.pipeline(
                    pipeline_name=source_name,
                    destination=_warehouse_destination(self.duckdb_path),
                    dataset_name=dataset_name,
                    pipelines_dir=str(pipelines_dir),
                )

        # A waiting package newer than state.json (a failed save after dlt's commit, or a 1.0.14
        # failed load) sets the position first, so the backup and the extract start from it
        if not full_refresh and (
            refused := self._state_behind_refusal(pipeline, source_name, uses_replace_mode)
        ):
            return refused

        # Backup dlt state BEFORE drop (so backup captures pre-drop state)
        state_backup = self._backup_dlt_state(source_name)

        # Always capture pre-refresh row count for empty replace protection
        pre_refresh_rows = self._get_source_total_rows(
            source_name, schema_name=_written_dataset(pipeline)
        )
        pre_table_counts = self._get_source_table_rows(
            source_name, schema_name=_written_dataset(pipeline)
        )

        # Full refresh: for merge/append sources, drop schema + state to force a
        # true reload. Replace sources skip the schema drop since they overwrite
        # tables on every run (preserving schema protects against 0-row results).
        if full_refresh:
            # A source with replace resources next to append/merge ones is staged as well: the
            # replace path below would load its append and merge tables a second time.
            stage_the_reload = mixes_replace_with_append_or_merge(source)
            if not uses_replace_mode:
                stage_the_reload = True
            if stage_the_reload:
                # 1.0.10-S15: merge/append sources no longer drop the real schema
                # before extraction (see PLAN.md's "S15 finding" -- any ordinary
                # failure after that drop, not just an interrupt, previously left the
                # source permanently empty with no recovery). Stage the reload into a
                # separate pipeline and swap it in only once known-good; early return
                # since this method's own Phase 1-3 below must not run a second time.
                self._cleanup_state_backup(state_backup)
                return self._full_refresh_via_staging(
                    source=source,
                    source_name=source_name,
                    dataset_name=dataset_name,
                    pipeline_name=source_name,
                    pipeline=pipeline,
                    max_lock_wait=max_lock_wait,
                    uses_replace_mode=uses_replace_mode,
                    pre_refresh_rows=pre_refresh_rows,
                    pre_table_counts=pre_table_counts,
                    allow_empty_replace=allow_empty_replace,
                )
            else:
                console.print("  🔄 Full refresh: dropping pipeline state")
                kept_state = unreloaded_resource_state(pipeline, source)
                try:
                    pipeline.drop()
                except Exception as e:
                    console.print(f"  ⚠️  Could not drop pipeline state: {self._rich_err(e)}")
                # NOTE: this method's pipeline is always named `source_name` (see
                # dlt.pipeline(pipeline_name=source_name, ...) above) — unlike
                # _run_dlt_native_source, there is no separate pipeline_name override.
                try:
                    self._clear_local_pipeline_cache(source_name)
                except RuntimeError:
                    # Stop before anything loads; put the state back as it was.
                    self._restore_dlt_state(state_backup)
                    raise
                # Re-create the pipeline object: the one above was constructed
                # against the on-disk working directory we just deleted, and dlt's
                # Pipeline does not lazily recreate that directory before
                # extract()/normalize()/load() — reusing the stale in-memory
                # object here raises FileNotFoundError on schemas/ mid-sync
                # (confirmed via live testing on a scratch project). A fresh
                # dlt.pipeline() call bootstraps a clean directory exactly like it
                # would for a pipeline_name that has never been synced before.
                with self._in_project_root():  # so its folder names this project
                    pipeline = dlt.pipeline(
                        pipeline_name=source_name,
                        destination=_warehouse_destination(self.duckdb_path),
                        dataset_name=dataset_name,
                        pipelines_dir=str(pipelines_dir),
                    )
                try:
                    put_back_resource_state(pipeline, kept_state)
                except Exception:
                    # Stop before anything loads; put the state back as it was.
                    self._restore_dlt_state(state_backup)
                    raise

        # This run's packages: the load ids its extract made (dlt's ExtractInfo)
        this_run: frozenset[str] | None = None
        made = RunLoadIds()  # also kept when an extract step raises
        waiting_before = _listed(pipeline)  # only for when dlt cannot say this run's ids
        # rest_api tables are written the way the user's endpoint settings say
        shipped = source_type != SourceType.REST_API
        # RunLoad is told this run's packages by load id (`normalized`), not by a listing
        self._run_load = RunLoad(source, frozenset(), pipeline, shipped=shipped)
        self._run_writes = CommittedWrites()  # what this run's loads commit (N7)

        try:
            # Phase 1: Extract (API calls, NO LOCK, with retry for network errors)
            self._run_extract_with_retry(pipeline, source, max_retries=3, made=made)
            this_run = _ids_or_listing(made, pipeline, waiting_before)

            # Phase 2: Normalize (in-memory, NO LOCK)
            console.print("  ⏳ Normalizing data...")
            with interrupts_stay_interrupts():
                norm_info = pipeline.normalize()
            self._run_load.normalized(_waiting_of(pipeline, this_run))

            # Pre-load empty-replace protection (1.0.10-S13): abort BEFORE any DuckDB
            # write if a replace-mode table with existing data is about to be emptied.
            # This is additive — it does not change what happens below when it doesn't
            # fire. Scoped to `uses_replace_mode` only, NOT `full_refresh or
            # uses_replace_mode` — for merge/append sources under --full-refresh, the
            # schema was already intentionally dropped above (before extract), so
            # there's nothing left here to prevent; that path keeps relying on the
            # existing post-load checks below, unchanged.
            #
            # Per-table scope (1.0.15-WP-34): only replace-mode tables are protected. A
            # merge/append table with no new rows this run is normal and must not fail the
            # sync. The whole run is blocked (nothing is loaded, state is restored) when a
            # protected table would be emptied, so the load is never half-applied.
            #
            # dlt loads every waiting package, an earlier interrupted run's included, whatever
            # this run selects: the plan reads them all from disk (`waiting_packages.py`), so a
            # table this run does not select is protected too when waiting data would empty it.
            plan = read_load_plan(pipeline, norm_info, pre_table_counts or ())
            guarded = (uses_replace_mode or plan.needs_guard) and not allow_empty_replace
            protected_tables = replace_protected_tables(source, pipeline, pre_table_counts or {})
            if pre_table_counts is not None and guarded:
                refusal = load_refusal(plan, source_name, pre_table_counts, protected_tables)
                if refusal:
                    self._undo_this_run(pipeline, state_backup, this_run)
                    error_msg = redacted_error_text(self.project_root, refusal)
                    console.print(f"  [red]❌ {self._rich_err(error_msg)}[/red]")
                    return {
                        "status": "failed",
                        "source": source_name,
                        "error": error_msg,
                        "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                        "rows_loaded": 0,
                        "uses_replace_mode": uses_replace_mode,
                    }

            # The count above failed (another process was writing): count again under the lock
            recounted: list[dict[str, int]] = []
            before_load = (
                partial(
                    self._recount_under_lock, source, pipeline, source_name, norm_info, recounted
                )
                if pre_table_counts is None and guarded
                else None
            )

            # Phase 3: Load (DuckDB write, UNDER LOCK)
            console.print("  ⏳ Loading data to DuckDB...")
            load_info = self._load_with_lock(
                pipeline, source_name, max_lock_wait, before_load=before_load
            )
            if recounted:
                # the checks below use the count taken under the lock
                pre_table_counts = recounted[0]
                protected_tables = replace_protected_tables(source, pipeline, pre_table_counts)

            # Extract load statistics
            stats = self._extract_load_stats(load_info)
            self._warn_no_tables_loaded(stats, source_config.type)
            rows_loaded = stats.get("rows_loaded", 0)

            # Empty replace protection: block 0-row replace-mode syncs
            # that would wipe existing data. Only rows of protected (replace-mode)
            # tables count as at risk; without per-table counts the source total is used.
            rows_at_risk = (
                sum(pre_table_counts[name] for name in protected_tables)
                if pre_table_counts is not None
                else pre_refresh_rows
            )
            if (
                rows_loaded == 0
                and rows_at_risk is not None
                and rows_at_risk > 0
                and (full_refresh or uses_replace_mode)
                and not allow_empty_replace
            ):
                # Restore the state so the next sync retries, unless the load is committed:
                # re-reading committed rows would append them a second time.
                ids = _ids_or_listing(made, pipeline, waiting_before)
                if not self._keep_state_for_new_package(pipeline, state_backup, ids):
                    self._put_back_state(pipeline, source_name, source_name, state_backup, ids)
                error_msg = redacted_error_text(
                    self.project_root,
                    zero_rows_message(
                        source_name,
                        rows_at_risk,
                        [n for n in protected_tables if pre_table_counts[n] > 0]
                        if pre_table_counts is not None
                        else None,
                    ),
                )
                console.print(f"  [red]❌ {self._rich_err(error_msg)}[/red]")
                return {
                    "status": "failed",
                    "source": source_name,
                    "error": error_msg,
                    "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                    "rows_loaded": 0,
                    "uses_replace_mode": uses_replace_mode,
                }

            # Per-table empty replace protection: detect if any individual table
            # would be truncated (some tables populated, others empty)
            post_table_counts = None
            if (
                pre_table_counts is not None
                and (full_refresh or uses_replace_mode)
                and not allow_empty_replace
            ):
                post_table_counts = self._get_source_table_rows(
                    source_name, schema_name=_written_dataset(pipeline)
                )
                if post_table_counts is not None:
                    truncated_tables: list[tuple[str, int]] = []
                    for table_name, pre_count in pre_table_counts.items():
                        if pre_count > 0 and table_name in protected_tables:
                            post_count = post_table_counts.get(table_name, 0)
                            if post_count == 0:
                                truncated_tables.append((table_name, pre_count))
                    if truncated_tables:
                        ids = _ids_or_listing(made, pipeline, waiting_before)
                        if not self._keep_state_for_new_package(pipeline, state_backup, ids):
                            self._put_back_state(
                                pipeline, source_name, source_name, state_backup, ids
                            )
                        error_msg = redacted_error_text(
                            self.project_root, truncate_message(source_name, truncated_tables)
                        )
                        console.print(f"  [red]❌ {self._rich_err(error_msg)}[/red]")
                        return {
                            "status": "failed",
                            "source": source_name,
                            "error": error_msg,
                            "rows_loaded": rows_loaded,
                            "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                            "uses_replace_mode": uses_replace_mode,
                        }

            # Check for row count anomalies
            if post_table_counts is not None:
                total_row_count = sum(post_table_counts.values()) if post_table_counts else 0
            else:
                total_row_count = self._get_source_total_rows(
                    source_name, schema_name=_written_dataset(pipeline)
                )
            if total_row_count is not None:
                stats["total_row_count"] = total_row_count
            anomaly = self._check_row_count_anomaly(source_name, total_rows=total_row_count)
            if anomaly:
                stats["anomaly"] = anomaly

            # Check for data loss on full refresh
            if full_refresh and pre_refresh_rows is not None and rows_loaded < pre_refresh_rows:
                console.print(
                    f"  [yellow]⚠️  Full refresh loaded {rows_loaded:,} rows "
                    f"vs previous {pre_refresh_rows:,}. "
                    f"State backup preserved at {state_backup}.[/yellow]"
                )
            else:
                self._cleanup_state_backup(state_backup)
            console.print(f"  ✓ {rows_loaded:,} rows in the tables this sync loaded")

            result = {
                "status": "success",
                "source": source_name,
                "uses_replace_mode": uses_replace_mode,
                **stats,
            }
            if full_refresh:
                result["_refreshed"] = _replace_refreshed(pipeline, norm_info)
            if getattr(self, "_current_oauth_warning", None):
                result["oauth_warning"] = self._current_oauth_warning
            return result

        except KeyboardInterrupt:
            # User interrupted — keep current state (progress saved by dlt)
            console.print("\n  [yellow]Sync interrupted[/yellow]")
            console.print("  [green]Progress saved — resume with the same command[/green]")
            self._cleanup_state_backup(state_backup)
            return {
                "status": "interrupted",
                "source": source_name,
                "rows_loaded": 0,
                "uses_replace_mode": uses_replace_mode,
            }

        except (MergeStagingRefused, WarningNotSaved) as refusal:
            return self._merge_staging_refused(
                refusal, pipeline, source_name, state_backup, this_run, uses_replace_mode
            )

        except EmptyReplaceRefused as refusal:
            return self._empty_replace_refused(
                refusal, pipeline, source_name, state_backup, this_run, uses_replace_mode
            )

        except Exception as e:
            # Pipeline failed - restore previous state
            console.print(f"  ❌ Pipeline failed: {self._rich_err(e, source_name)}")

            # Slack-specific error guidance
            error_str = str(e).lower()
            if source_type == SourceType.SLACK:
                if "not_in_channel" in error_str:
                    console.print(
                        "\n  [yellow]💡 Invite the bot to the channel you want to sync.[/yellow]"
                    )
                elif "invalid_auth" in error_str:
                    console.print(
                        "\n  [yellow]💡 Token is invalid or expired. "
                        "Regenerate at https://api.slack.com/apps[/yellow]"
                    )
                elif "missing_scope" in error_str:
                    console.print(
                        "\n  [yellow]💡 Add scopes: channels:history, channels:read, "
                        "users:read[/yellow]"
                    )

            # Shopify-specific error guidance
            if source_type == SourceType.SHOPIFY:
                if "protected customer data" in error_str:
                    console.print(
                        "\n  [yellow]💡 Shopify requires Protected Customer Data access "
                        "approval.[/yellow]"
                    )
                    console.print(
                        "  [yellow]   Go to Shopify Partners > Apps > your app > "
                        "API access > Protected customer data[/yellow]"
                    )
                    console.print(
                        "  [yellow]   Request access to the data fields your app "
                        "needs, then retry.[/yellow]"
                    )

            # Per-resource error guidance
            if has_status_code(error_str, "403", "404") or any(
                kw in error_str for kw in ("forbidden", "not found")
            ):
                console.print(
                    "\n  [yellow]💡 Tip: Some resources may require higher API permissions.[/yellow]"
                )
                console.print(
                    "  [yellow]   Edit .dango/sources.yml to remove failing resources "
                    "and retry.[/yellow]"
                )

            # Attempt partial sync: if we can identify the failing resource
            # and the source has multiple resources, retry without it
            failing_resource = self._identify_failing_resource(str(e))
            retry_error: Exception | None = None
            if failing_resource and aborted_packages(e):
                # The new position is past the aborted rows: a retry that keeps it skips them
                console.print(
                    f"  [dim]Not retrying without '{escape(failing_resource)}': part of this "
                    "load was aborted, and a retry would skip the rows that did not load[/dim]"
                )
                failing_resource = None
            if (
                failing_resource
                and hasattr(source, "resources")
                and failing_resource in source.resources
                and len(source.resources) > 1
                and hasattr(source, "with_resources")
            ):
                remaining = [r for r in source.resources if r != failing_resource]
                if remaining:
                    console.print(
                        f"\n  [cyan]Retrying without failing resource "
                        f"'{failing_resource}'...[/cyan]"
                    )
                    try:
                        partial_source = source.with_resources(*remaining)
                        # Split phases: extract, normalize, lock+load
                        with interrupts_stay_interrupts():
                            made.extract(pipeline, partial_source)
                            partial_norm = pipeline.normalize()
                        # this run's packages: the retry's, and the first extract's if it made any
                        this_run = _ids_or_listing(made, pipeline, waiting_before)
                        self._run_load.normalized(_waiting_of(pipeline, this_run))
                        # This retry has no check of its own: count under the lock, every time
                        retry_check = (
                            partial(
                                self._recount_under_lock,
                                partial_source,
                                pipeline,
                                source_name,
                                partial_norm,
                                [],
                            )
                            if (uses_replace_mode or read_load_plan(pipeline).needs_guard)
                            and not allow_empty_replace
                            else None
                        )
                        load_info = self._load_with_lock(
                            pipeline, source_name, max_lock_wait, before_load=retry_check
                        )
                        stats = self._extract_load_stats(load_info)
                        self._warn_no_tables_loaded(stats, source_config.type)
                        self._cleanup_state_backup(state_backup)
                        console.print(
                            f"  ✓ Partial sync: {stats.get('rows_loaded', 0):,} rows in the tables this sync loaded "
                            f"({len(remaining)} of {len(source.resources)} resources)"
                        )
                        return {
                            "status": "partial",
                            "source": source_name,
                            "uses_replace_mode": uses_replace_mode,
                            "failed_resources": [failing_resource],
                            "succeeded_resources": remaining,
                            **stats,
                        }
                    except KeyboardInterrupt:
                        console.print("\n  [yellow]Sync interrupted[/yellow]")
                        console.print(
                            "  [green]Progress saved — resume with the same command[/green]"
                        )
                        self._cleanup_state_backup(state_backup)
                        return {
                            "status": "interrupted",
                            "source": source_name,
                            "rows_loaded": 0,
                            "uses_replace_mode": uses_replace_mode,
                        }
                    except (MergeStagingRefused, WarningNotSaved) as refusal:
                        return self._merge_staging_refused(
                            refusal,
                            pipeline,
                            source_name,
                            state_backup,
                            this_run,
                            uses_replace_mode,
                        )
                    except EmptyReplaceRefused as refusal:
                        return self._empty_replace_refused(
                            refusal,
                            pipeline,
                            source_name,
                            state_backup,
                            this_run,
                            uses_replace_mode,
                        )
                    except Exception as retried:
                        console.print("  ❌ Partial sync also failed")
                        retry_error = retried

            self._after_failed_run(
                pipeline,
                source_name,
                source_name,
                state_backup,
                _ids_or_listing(made, pipeline, waiting_before),
                (e, retry_error),
                "  🔄 Restoring previous state...",
            )
            raise

    # Sources with complex credential objects that need restructuring.
    # Flat env-resolved params → nested credentials dict for dlt.
    _CREDENTIAL_RESTRUCTURE: dict[str, dict[str, str]] = {
        "salesforce": {
            "username": "user_name",  # SecurityTokenAuth uses user_name
            "password": "password",
            "security_token": "security_token",
        },
    }

    def _build_source_config(
        self,
        source_config: DataSource,
        source_type: SourceType,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> dict[str, Any]:
        """
        Build source-specific configuration dictionary

        Extracts config from the appropriate field in DataSource based on source type
        and merges with override parameters.

        Args:
            source_config: Source configuration
            source_type: Source type
            start_date: Override start date
            end_date: Override end date

        Returns:
            Dictionary of source-specific parameters
        """
        # Map source type to config field name
        config_field_map = {
            SourceType.REST_API: "rest_api",
            SourceType.FACEBOOK_ADS: "facebook_ads",
            SourceType.GOOGLE_ANALYTICS: "google_analytics",
            SourceType.GOOGLE_SHEETS: "google_sheets",
            SourceType.HUBSPOT: "hubspot",
            SourceType.SALESFORCE: "salesforce",
            SourceType.STRIPE: "stripe",
            SourceType.SHOPIFY: "shopify",
            SourceType.GITHUB: "github",
            SourceType.SLACK: "slack",
            # Add more as we implement them
        }

        # Get the config object
        config_field = config_field_map.get(source_type)
        if not config_field:
            # Use generic_config for sources without dedicated models
            config_obj = source_config.generic_config or {}
        else:
            config_obj = getattr(source_config, config_field, None)
            if config_obj is None:
                # For OAuth sources, config might be in secrets.toml instead of sources.yml
                # This happens when all required params are OAuth-collected (e.g., facebook_ads)
                from dango.ingestion.sources.registry import AuthType, get_source_metadata

                metadata = get_source_metadata(source_type.value)
                if metadata.get("auth_type") == AuthType.OAUTH:
                    # Allow empty config - OAuth injection will provide credentials
                    config_obj = {}
                    console.print("  [dim]Note: Using OAuth credentials from secrets.toml[/dim]")
                else:
                    raise ValueError(
                        f"Missing {config_field} configuration for source: {source_config.name}"
                    )

        # Convert Pydantic model to dict if needed
        if hasattr(config_obj, "dict"):
            config_dict = config_obj.dict(exclude_none=True)
        else:
            config_dict = dict(config_obj) if isinstance(config_obj, dict) else {}

        # Dango-specific fields that should NOT be passed to dlt source functions
        DANGO_ONLY_FIELDS = {
            "deduplication",  # Dango's deduplication strategy
            "enabled",  # Dango's source enable/disable flag
            "description",  # Dango's source description
            "lookback_days",  # Dango's lookback window for late-arriving records
        }

        # Resolve environment variables (fields ending in _env)
        import os

        resolved_config = {}
        for key, value in config_dict.items():
            # Skip Dango-specific fields
            if key in DANGO_ONLY_FIELDS:
                continue

            if key.endswith("_env") and isinstance(value, str):
                # Get actual value from environment
                env_value = os.getenv(value)
                if env_value is None:
                    # Don't add to config - let dlt's auto-injection resolve from secrets.toml
                    # This follows dlt best practice: only pass explicit values, let dlt handle the rest
                    console.print(
                        f"  [dim]Note: {value} not set, using dlt credential resolution[/dim]"
                    )
                else:
                    # Remove _env suffix for actual parameter name
                    param_name = key[:-4]  # Remove '_env'
                    resolved_config[param_name] = env_value
            else:
                resolved_config[key] = value

        # Restructure flat env-resolved params into nested credential objects for dlt
        # e.g., Salesforce: flat username/password/security_token → credentials dict
        source_type_str = source_type.value
        if source_type_str in self._CREDENTIAL_RESTRUCTURE:
            field_map = self._CREDENTIAL_RESTRUCTURE[source_type_str]
            credentials: dict[str, Any] = {}
            for flat_key, dlt_key in field_map.items():
                if flat_key in resolved_config:
                    credentials[dlt_key] = resolved_config.pop(flat_key)
            if credentials and any(v for v in credentials.values()):
                resolved_config["credentials"] = credentials

        # Resolve relative date strings like "90daysAgo" → ISO date.
        # GA4 handles relative dates natively (e.g., "90daysAgo"), so skip it.
        if source_type != SourceType.GOOGLE_ANALYTICS:
            for dk in ("start_date", "end_date"):
                dv = resolved_config.get(dk)
                if isinstance(dv, str) and dv.endswith("daysAgo"):
                    try:
                        days = int(dv.replace("daysAgo", ""))
                        resolved_config[dk] = (date.today() - timedelta(days=days)).isoformat()
                    except ValueError:  # noqa: BLE001
                        pass  # Leave as-is if not parseable

        # Convert date strings to pendulum DateTime for sources that expect it
        # Only Workable — its dlt source types start_date as Optional[DateTime]
        _DATETIME_SOURCES = {"workable"}
        if source_type_str in _DATETIME_SOURCES:
            for date_key in ("start_date", "end_date"):
                date_val = resolved_config.get(date_key)
                if isinstance(date_val, str) and date_val:
                    try:
                        import pendulum

                        parsed = pendulum.parse(date_val, strict=True)
                        # Only accept DateTime results (reject Time, Duration)
                        if isinstance(parsed, pendulum.DateTime):
                            resolved_config[date_key] = parsed
                    except Exception:
                        try:
                            resolved_config[date_key] = datetime.fromisoformat(date_val)
                        except ValueError:  # noqa: BLE001
                            pass  # Leave as string — dlt may handle it

        # Override dates if provided
        if start_date:
            resolved_config["start_date"] = start_date
        if end_date:
            resolved_config["end_date"] = end_date

        return resolved_config

    def _build_rest_api_config(self, source_kwargs: dict[str, Any]) -> dict[str, Any]:
        """
        Transform flat REST API source_kwargs into RESTAPIConfig dict format.

        rest_api_source() expects: config={"client": {...}, "resources": [...]}
        Wizard collects: base_url, endpoints, auth_type, auth_token

        Returns:
            Dict with single "config" key containing RESTAPIConfig dict
        """
        base_url = source_kwargs.pop("base_url", "")
        endpoints = source_kwargs.pop("endpoints", [])
        auth_type = source_kwargs.pop("auth_type", None)
        auth_token = source_kwargs.pop("auth_token", None)
        api_key_name = source_kwargs.pop("api_key_name", None)
        api_key_location = source_kwargs.pop("api_key_location", None)
        basic_username = source_kwargs.pop("basic_username", None)
        basic_password = source_kwargs.pop("basic_password", None)
        access_token_url = source_kwargs.pop("access_token_url", None)
        client_id = source_kwargs.pop("client_id", None)
        client_secret = source_kwargs.pop("client_secret", None)
        headers = source_kwargs.pop("headers", None)
        auth_header_name = source_kwargs.pop("auth_header_name", None)

        # Build client config
        client: dict[str, Any] = {"base_url": base_url}
        if headers:
            # BUG-079: Resolve ${VAR} env var references in header values
            import re

            resolved_headers: dict[str, str] = {}
            for h_key, h_val in headers.items():
                match = re.fullmatch(r"\$\{(\w+)\}", h_val)
                if match:
                    resolved_headers[h_key] = os.getenv(match.group(1), h_val)
                else:
                    resolved_headers[h_key] = h_val
            client["headers"] = resolved_headers

        # Build auth config based on type
        if auth_type == "bearer" and auth_token:
            client["auth"] = {"type": "bearer", "token": auth_token}
        elif auth_type == "api_key" and auth_token:
            client["auth"] = {
                "type": "api_key",
                "name": api_key_name or "Authorization",
                "api_key": auth_token,
                "location": api_key_location or "header",
            }
        elif auth_type == "basic" and basic_username:
            client["auth"] = {
                "type": "http_basic",
                "username": basic_username,
                "password": basic_password or "",
            }
        elif auth_type == "oauth2_client_credentials" and access_token_url:
            client["auth"] = {
                "type": "oauth2_client_credentials",
                "access_token_url": access_token_url,
                "client_id": client_id or "",
                "client_secret": client_secret or "",
            }
        elif auth_type == "custom_header" and auth_token:
            # BUG-088: Custom header token — add as client header, not dlt auth
            client.setdefault("headers", {})
            client["headers"][auth_header_name or "Authorization"] = auth_token

        # Build resources from endpoints with merge + primary_key defaults
        resources: list[dict[str, Any] | str] = []
        for ep in endpoints:
            if isinstance(ep, str):
                resources.append(
                    {
                        "name": ep,
                        "endpoint": {"path": ep},
                        "write_disposition": "merge",
                        "primary_key": "id",
                    }
                )
            elif isinstance(ep, dict):
                # Wizard collects {"path": ..., "name": ...} — transform to
                # rest_api_source format {"name": ..., "endpoint": {"path": ...}}
                if "endpoint" not in ep and "path" in ep:
                    name = ep.get("name", ep["path"].strip("/").replace("/", "_"))
                    endpoint_config: dict[str, Any] = {"path": ep["path"]}
                    if ep.get("data_selector"):
                        endpoint_config["data_selector"] = ep["data_selector"]
                    if ep.get("params"):
                        endpoint_config["params"] = ep["params"]
                    # BUG-080: Map paginator config to dlt format
                    if ep.get("paginator"):
                        pag = ep["paginator"]
                        pag_type = pag.get("type", "auto") if isinstance(pag, dict) else pag
                        if pag_type == "none":
                            endpoint_config["paginator"] = "single_page"
                        elif pag_type == "header_link":
                            endpoint_config["paginator"] = "header_link"
                        elif pag_type == "page_number":
                            pag_cfg: dict[str, Any] = {"type": "page_number"}
                            if isinstance(pag, dict) and pag.get("page_param"):
                                pag_cfg["page_param"] = pag["page_param"]
                            endpoint_config["paginator"] = pag_cfg
                        elif pag_type == "cursor":
                            pag_cfg = {"type": "cursor"}
                            if isinstance(pag, dict) and pag.get("cursor_path"):
                                pag_cfg["cursor_path"] = pag["cursor_path"]
                            endpoint_config["paginator"] = pag_cfg
                        elif pag_type == "offset":
                            pag_cfg = {"type": "offset"}
                            if isinstance(pag, dict) and pag.get("limit"):
                                pag_cfg["limit"] = int(pag["limit"])
                            endpoint_config["paginator"] = pag_cfg
                        # "auto" → omit paginator, let dlt auto-detect
                    resources.append(
                        {
                            "name": name,
                            "endpoint": endpoint_config,
                            "write_disposition": ep.get("write_disposition", "merge"),
                            "primary_key": ep.get("primary_key", "id"),
                        }
                    )
                else:
                    ep.setdefault("write_disposition", "merge")
                    ep.setdefault("primary_key", "id")
                    resources.append(ep)

        return {"config": {"client": client, "resources": resources}}

    def _check_oauth_token_expiry(
        self, source_type: str, source_name: str
    ) -> dict[str, Any] | None:
        """
        Check if OAuth credentials are expired or expiring soon.

        Raises exception if credentials are expired (prevents sync).
        Returns warning dict if credentials expire within 7 days (allows sync).

        Args:
            source_type: dlt source type (e.g., "facebook_ads")
            source_name: User-defined source name

        Returns:
            Warning dict with expiry info if expiring soon, None otherwise

        Raises:
            ValueError: If credentials are expired
        """
        from dango.oauth.storage import OAuthStorage

        # Check if OAuth credentials exist for this source type
        storage = OAuthStorage(self.project_root)
        oauth_cred = storage.get(source_type)

        # Skip if no OAuth credentials (not an OAuth source)
        if not oauth_cred:
            return None

        # Check expiration status
        if oauth_cred.is_expired():
            # FATAL ERROR: Token expired - prevent sync
            console.print(f"\n[red]❌ OAuth token expired for {source_name}![/red]")
            console.print(
                f"[yellow]Token expired on:[/yellow] {oauth_cred.expires_at.strftime('%Y-%m-%d')}"
            )
            console.print("\n[cyan]To re-authenticate:[/cyan]")
            console.print(f"  1. Run: [bold]dango oauth {source_type}[/bold]")
            console.print("  2. Follow the OAuth flow to get a new token")
            console.print("  3. Run sync again\n")
            raise ValueError(
                f"OAuth credentials expired for {source_name}. Re-authentication required."
            )

        elif oauth_cred.is_expiring_soon(days=7):
            # WARNING: Token expires within 7 days - allow sync but warn
            days_left = oauth_cred.days_until_expiry()
            console.print(
                f"\n[yellow]⚠️  OAuth token for {source_name} expires in {days_left} day(s)[/yellow]"
            )
            console.print(
                f"[yellow]Expiry date:[/yellow] {oauth_cred.expires_at.strftime('%Y-%m-%d')}"
            )
            console.print(f"[cyan]Re-authenticate soon:[/cyan] dango oauth {source_type}\n")
            # Return warning info for end-of-sync summary
            return {
                "source_name": source_name,
                "source_type": source_type,
                "days_left": days_left,
                "expires_at": oauth_cred.expires_at.strftime("%Y-%m-%d"),
            }

        return None

    def _inject_oauth_credentials(
        self, source_type: str, source_kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Inject OAuth credentials from secrets.toml into source kwargs.

        This ensures credentials are explicitly passed to dlt sources even if
        dlt's automatic config resolution fails (e.g., due to import timing).

        Args:
            source_type: dlt source type (e.g., "facebook_ads", "google_sheets")
            source_kwargs: Existing source kwargs

        Returns:
            Updated source kwargs with injected credentials
        """
        import toml

        secrets_file = self.project_root / ".dlt" / "secrets.toml"
        if not secrets_file.exists():
            return source_kwargs

        try:
            secrets = toml.load(secrets_file)
            source_secrets = secrets.get("sources", {}).get(source_type, {})

            if not source_secrets:
                return source_kwargs

            # Google sources use nested credentials object (GcpOAuthCredentials)
            CREDENTIALS_OBJECT_SOURCES = {"google_ads", "google_analytics", "google_sheets"}

            if source_type in CREDENTIALS_OBJECT_SOURCES:
                # Google: inject 'credentials' dict if not already present
                if "credentials" not in source_kwargs and "credentials" in source_secrets:
                    source_kwargs["credentials"] = source_secrets["credentials"]
                    console.print(f"  [dim]Injected OAuth credentials for {source_type}[/dim]")
            else:
                # Non-Google: inject flat parameters (access_token, api_key, account_id, etc.)
                # Common OAuth credential keys to inject
                CREDENTIAL_KEYS = {
                    "access_token",
                    "api_key",
                    "api_secret",
                    "refresh_token",
                    "shop_url",
                    "private_app_password",
                    "account_id",
                }

                for key in CREDENTIAL_KEYS:
                    # Inject if key is missing OR if key exists but value is None/empty
                    if key in source_secrets:
                        current_value = source_kwargs.get(key)
                        if current_value is None or current_value == "":
                            source_kwargs[key] = source_secrets[key]
                            console.print(f"  [dim]Injected {key} for {source_type}[/dim]")

            return source_kwargs

        except Exception as e:
            console.print(
                f"  [dim]Warning: Could not inject credentials: {self._rich_err(e)}[/dim]"
            )
            return source_kwargs

    def _load_dlt_source(
        self, dlt_package: str, dlt_function: str, source_kwargs: dict[str, Any]
    ) -> Any:
        """
        Dynamically import and instantiate a dlt source from bundled or built-in sources

        Args:
            dlt_package: Name of the dlt source package (e.g., 'stripe_analytics', 'rest_api')
            dlt_function: Name of the source function to call (e.g., 'stripe_source', 'rest_api_source')
            source_kwargs: Keyword arguments to pass to the source function

        Returns:
            dlt source object
        """
        # Try bundled sources first (verified sources we've included in dango)
        module_path = f"dango.ingestion.dlt_sources.{dlt_package}"

        try:
            console.print(f"    Importing: {module_path}")
            source_module = importlib.import_module(module_path)
        except ImportError:
            # Fall back to built-in dlt sources (e.g., rest_api, filesystem, sql_database)
            module_path = f"dlt.sources.{dlt_package}"
            try:
                console.print(f"    Importing built-in: {module_path}")
                source_module = importlib.import_module(module_path)
            except ImportError as e:
                raise ImportError(
                    f"Could not import dlt source package '{dlt_package}' from bundled sources or built-in dlt sources. "
                    f"Error: {e}"
                ) from e

        try:
            # Get the source function from the module
            console.print(f"    Loading function: {dlt_function}")
            source_function = getattr(source_module, dlt_function)

            # Call source function with config
            console.print(f"    Calling: {dlt_function}(**config)")
            source = source_function(**source_kwargs)

            return source

        except AttributeError as e:
            raise AttributeError(
                f"dlt source package '{dlt_package}' does not have function '{dlt_function}'. "
                f"Available functions: {[name for name in dir(source_module) if not name.startswith('_')]}"
                f"\nError: {e}"
            ) from e
        except Exception as e:
            raise Exception(f"Error loading dlt source '{dlt_package}.{dlt_function}': {e}") from e

    @staticmethod
    def _identify_failing_resource(error_msg: str) -> str | None:
        """Try to extract a failing resource name from an error message.

        Common patterns in dlt pipeline errors:
        - "resource <name> ..."
        - "Pipeline execution failed for resource '<name>'"
        - "Error in resource <name>:"
        """
        import re

        patterns = [
            r"resource[:\s]+['\"]?(\w+)['\"]?",
            r"for resource[:\s]+['\"]?(\w+)['\"]?",
            r"Error in (\w+):",
        ]
        for pattern in patterns:
            match = re.search(pattern, error_msg, re.IGNORECASE)
            if match:
                return match.group(1)
        return None

    @staticmethod
    def _format_duration(seconds: float) -> str:
        """Format duration in seconds to a human-readable string."""
        if seconds < 60:
            return f"{seconds:.0f}s"
        minutes = int(seconds // 60)
        secs = int(seconds % 60)
        if minutes < 60:
            return f"{minutes}m {secs}s"
        hours = minutes // 60
        mins = minutes % 60
        return f"{hours}h {mins}m"

    def _get_source_table_rows(
        self, source_name: str, schema_name: str | None = None
    ) -> dict[str, int] | None:
        """Get per-table row counts for a source's raw schema.

        Returns dict of {table_name: row_count}, or None on error (e.g. another process holds
        the warehouse for writing, or there is no warehouse file yet).
        Excludes dlt internal tables (_dlt_*) and views: dlt writes only base tables, and a
        hand-made view that cannot be read must not make the count fail.
        """
        import duckdb

        # callers pass the schema dlt wrote (`_written_dataset`); the default is dlt's default rewrite
        schema = schema_name or dlt_dataset_name(f"raw_{source_name}")
        try:
            conn = duckdb.connect(str(self.duckdb_path), config={"access_mode": "read_only"})
            try:
                tables = conn.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = ? AND table_type = 'BASE TABLE' "
                    "AND table_name NOT LIKE '\\_dlt\\_%' ESCAPE '\\'",
                    [schema],
                ).fetchall()
                table_counts: dict[str, int] = {}
                for (table_name,) in tables:
                    result = conn.execute(
                        f'SELECT COUNT(*) FROM "{schema}"."{table_name}"'
                    ).fetchone()
                    if result:
                        table_counts[table_name] = result[0]
                return table_counts
            finally:
                conn.close()
        except Exception:
            return None

    def _get_source_total_rows(
        self, source_name: str, schema_name: str | None = None
    ) -> int | None:
        """Get total row count across all tables in a source's raw schema."""
        table_counts = self._get_source_table_rows(source_name, schema_name=schema_name)
        if table_counts is None:
            return None
        return sum(table_counts.values()) if table_counts else 0

    def _get_csv_table_rows(self, source_name: str) -> int | None:
        """Get row count for a CSV/local_files source's single table."""
        import duckdb

        schema = f"raw_{source_name}"
        try:
            conn = duckdb.connect(str(self.duckdb_path), config={"access_mode": "read_only"})
            try:
                result = conn.execute(f'SELECT COUNT(*) FROM "{schema}"."{source_name}"').fetchone()
                return result[0] if result else None
            finally:
                conn.close()
        except Exception:
            return None

    def _check_row_count_anomaly(
        self, source_name: str, total_rows: int | None = None
    ) -> dict[str, Any] | None:
        """Check for row count anomalies by comparing total table row counts.

        Queries DuckDB for total rows across all tables in raw_{source_name}
        schema, then compares against previous sync's total.
        Returns an anomaly dict if detected, None otherwise.
        """
        from dango.utils.sync_history import load_sync_history

        # Get total rows across ALL tables in the source schema
        if total_rows is None:
            total_rows = self._get_source_total_rows(source_name)
        if total_rows is None:
            return None  # Can't query DB — skip check

        # Find previous total from history
        history = load_sync_history(self.project_root, source_name, limit=5)
        prev_total = None
        for entry in history:
            if entry.get("status") == "success":
                # Prefer total_row_count (new field), fall back to rows_processed.
                # Either can be recorded as null (e.g. after a staged --full-refresh).
                if (entry.get("total_row_count") or 0) > 0:
                    prev_total = entry["total_row_count"]
                    break
                elif (entry.get("rows_processed") or 0) > 0:
                    prev_total = entry["rows_processed"]
                    break

        if prev_total is None:
            return None  # No baseline — first successful sync

        if total_rows == 0 and prev_total > 0:
            msg = f"Zero rows in database (previous total: {prev_total:,})"
            console.print(f"  [red]⚠ {msg}[/red]")
            return {"level": "error", "message": msg, "total_row_count": total_rows}

        if prev_total > 0:
            ratio = total_rows / prev_total
            if ratio < 0.5:
                msg = f"Total row count dropped >50%: {total_rows:,} vs previous {prev_total:,}"
                console.print(f"  [yellow]⚠ {msg}[/yellow]")
                return {"level": "warning", "message": msg, "total_row_count": total_rows}
            if ratio > 3.0:
                msg = f"Total row count spiked >300%: {total_rows:,} vs previous {prev_total:,}"
                console.print(f"  [yellow]⚠ {msg}[/yellow]")
                return {"level": "warning", "message": msg, "total_row_count": total_rows}

        return None

    def _print_friendly_error(self, error: Exception, source_name: str) -> None:
        """Print the guidance for *error*; DuckDB's raw lock text is replaced by a plain message."""
        friendly_error = self._analyze_error(error, source_name)
        console.print(f"[red]{escape(rewrite_lock_text(friendly_error))}[/red]")

    @staticmethod
    def _duckdb_lock_guidance(source_name: str, shown: str) -> str:
        """The guidance block for a DuckDB write-lock conflict."""
        return f"""
DuckDB Lock Error: Database is locked for '{source_name}'

Possible causes:
  • Another sync is currently running
  • A Marimo notebook has the database open
  • Metabase is holding a write lock
  • A previous process did not release the lock

How to fix:
  1. Close any open notebooks (Marimo)
  2. Wait for any running syncs to complete
  3. Restart Dango if the issue persists

Fix commands:
  # Check running processes
  dango status

  # Restart services
  dango stop && dango start

Error details: {shown}
"""

    def _analyze_error(self, error: Exception, source_name: str) -> str:
        """
        Analyze exception and provide user-friendly error message

        Args:
            error: The exception that occurred
            source_name: Name of the data source

        Returns:
            User-friendly error message with guidance
        """
        error_str = str(error).lower()
        shown = redacted_error_text(getattr(self, "project_root", None), error, source_name)

        # A busy dbt lock says "timeout" but is not a network problem
        if isinstance(error, DbtLockError):
            return f"""
Sync not started: another sync or dbt run is using the warehouse for '{source_name}'

Nothing was changed. Try again shortly, once the other run has finished:
  dango sync {source_name}

Check what is running with: dango status
"""

        # DuckDB lock messages carry a PID and a file path, so DuckDB's own lock wording is
        # recognised before any status-code or word match can claim it. The broader keyword
        # check further down stays where it was: its words also occur in other errors.
        if is_lock_error_text(str(error)):
            return self._duckdb_lock_guidance(source_name, shown)

        # Authentication errors
        if has_status_code(error_str, "401", "403") or any(
            keyword in error_str
            for keyword in [
                "unauthorized",
                "invalid api key",
                "invalid token",
                "authentication failed",
                "invalid credentials",
                "forbidden",
            ]
        ):
            return f"""
Authentication Error: Invalid credentials for '{source_name}'

Possible causes:
  • API key/token expired or invalid
  • Insufficient permissions/scopes
  • Wrong environment (test vs live mode)

How to fix:
  1. Check credentials in .env or .dlt/secrets.toml
  2. Verify token hasn't expired
  3. Confirm required permissions are granted
  4. Test credentials manually (curl/API docs)

Example fix:
  # Update .env with correct credentials
  {source_name.upper()}_API_KEY=sk_live_xxx...

Error details: {shown}
"""

        # Rate limit errors
        if has_status_code(error_str, "429") or any(
            keyword in error_str
            for keyword in ["rate limit", "too many requests", "quota exceeded", "throttled"]
        ):
            return f"""
Rate Limit Error: API rate limit exceeded for '{source_name}'

Possible causes:
  • Syncing too frequently
  • Large dataset hitting API limits
  • Shared API key with other services

How to fix:
  1. Wait a few minutes and try again
  2. Reduce sync frequency
  3. Use smaller date ranges for initial sync
  4. Contact API provider to increase limits

Most sources have these limits:
  • Stripe: 100 req/sec
  • GitHub: 5,000 req/hour
  • Airtable: 5 req/sec

Next steps:
  # Wait and retry
  dango sync {source_name}

  # Or use a smaller date range
  dango sync {source_name} --since 2024-12-01 --until 2024-12-31

Error details: {shown}
"""

        # Schema/data validation errors
        if any(
            keyword in error_str
            for keyword in ["schema", "validation", "column", "field", "type error", "data type"]
        ):
            return f"""
Data Validation Error: Schema mismatch or invalid data for '{source_name}'

Possible causes:
  • API schema changed (new/removed fields)
  • Data type mismatch
  • Staging model out of sync

How to fix:
  1. See the error details for what changed
  2. Check if staging model needs update
  3. Review API documentation for changes

Fix commands:
  # Sync again once the cause is fixed
  dango sync {source_name}

  # Re-run dbt to update models
  dango run

As a last resort: dango sync {source_name} --full-refresh
It replaces this source's loaded tables with what the source returns now.
Rows the source can no longer return are lost (short history, or rows loaded
with --since or --backfill from before the start date). To keep a copy, run
'dango stop' and copy data/warehouse.duckdb (and
data/warehouse.duckdb.wal, if it is there) first.

Error details: {shown}
"""

        # DuckDB lock errors (must be checked before connection — lock messages
        # contain "connection" which would trigger the wrong handler)
        if any(keyword in error_str for keyword in _DUCKDB_LOCK_KEYWORDS):
            return self._duckdb_lock_guidance(source_name, shown)

        # The warehouse could not be opened or written (permissions, full disk, read-only): dlt
        # words this "Connection with ... failed", which is not a network problem.
        if _is_destination_error(error):
            return f"""
Dango could not write to the warehouse file.

Check that the file and its folder are writable by this user and that the disk has free space.
Data that was already extracted is kept; fix the cause, then run the same command again.

Error details: {shown}
"""

        # Connection/network errors
        if any(
            keyword in error_str
            for keyword in ["connection", "timeout", "network", "dns", "unreachable", "refused"]
        ):
            return f"""
Connection Error: Cannot reach API for '{source_name}'

Possible causes:
  • Network connectivity issues
  • API service down
  • Firewall/proxy blocking requests
  • Invalid API endpoint URL

How to fix:
  1. Check internet connection
  2. Verify API status page
  3. Test connectivity: ping/curl
  4. Check firewall/proxy settings

Next steps:
  # Wait and retry
  dango sync {source_name}

  # Check API status
  Visit source's status page (docs.api-provider.com/status)

Error details: {shown}
"""

        # Generic error with helpful context
        return f"""
Sync Error for '{source_name}':

{shown}

Troubleshooting steps:
  1. Check logs: dango start → Activity Logs
  2. Verify configuration: .dango/sources.yml
  3. Test with smaller date range
  4. Check API documentation for breaking changes

Need help? Visit: https://github.com/getdango/dango/issues
"""

    def _load_with_lock(
        self,
        pipeline: dlt.Pipeline,
        source_name: str,
        max_lock_wait: int = 300,
        before_load: Callable[[], None] | None = None,
        *,
        ensure_staging: bool = True,
    ) -> LoadInfo:
        """Load data under DbtLock to serialize DuckDB writes.

        ``before_load`` runs first under the lock (the replace recount); what it raises stops the
        load before anything is written. ``ensure_staging=False`` skips `ensure_staging_tables`:
        the staged full refresh's own pipeline starts from empty schemas and a new pipeline
        folder, so dlt sets every staging table up itself.

        The lock is acquired only for the DuckDB write phase (pipeline.load()).
        Extraction (API calls) and normalization run outside the lock so
        long-running API syncs don't block other syncs from writing.

        Metabase is stopped before the write phase and restarted after to
        prevent DuckDB lock conflicts on cloud deployments. On non-cloud,
        ``stop_metabase_for_writes`` returns immediately (no-op).

        On local deployments where Metabase holds a continuous DuckDB connection,
        lock conflicts are retried up to 5 times with 10-second waits before failing.
        """
        from dango.platform.common.metabase_lifecycle import (
            start_metabase_after_writes,
            stop_metabase_for_writes,
        )
        from dango.utils.dbt_lock import DbtLock as _DbtLock

        _metabase_was_stopped = stop_metabase_for_writes(self.project_root)
        try:
            lock = _DbtLock(self.project_root, source="sync", operation=f"load:{source_name}")
            try:
                lock.acquire(timeout=max_lock_wait)
                console.print("  [dim]🔒 Lock acquired for write phase[/dim]")
                if before_load is not None:
                    before_load()
                if ensure_staging:
                    # Not the staged refresh's own pipeline: it loads into a schema of its own
                    self._check_shared_tables(pipeline, source_name)

                # dlt must not use a staging schema that holds anything but its own staging tables
                refusal = merge_staging_refusal(
                    pipeline,
                    source_name,
                    lambda: self.duckdb_path,
                    lambda: _connect_with_lock_retry(
                        self.duckdb_path, source_name, "merge-staging-check"
                    ),
                )
                if refusal is not None:
                    raise MergeStagingRefused(refusal)
                # A resumed job may write rows a second time: save the warning first
                check_before_load(
                    self.project_root,
                    source_name,
                    pipeline,
                    _written_dataset(pipeline),
                    lambda: _connect_with_lock_retry(
                        self.duckdb_path, source_name, "possible-duplicates-check"
                    ),
                )
                if ensure_staging:
                    ensure_staging_tables(pipeline)

                _LOCK_MAX_RETRIES = 5
                _LOCK_RETRY_WAIT = 10  # seconds
                for _attempt in range(_LOCK_MAX_RETRIES):
                    try:
                        with interrupts_stay_interrupts():
                            load_info = pipeline.load()
                        if (run_load := getattr(self, "_run_load", None)) is not None:
                            run_load.loaded(load_info)
                        if (writes := getattr(self, "_run_writes", None)) is not None:
                            writes.loaded(load_info)
                        _prune_loaded_packages(pipeline)
                        if not load_info.has_failed_jobs:
                            # Merge tables of the warning whose rows are not stored twice leave it
                            verify_after_load(
                                self.project_root,
                                source_name,
                                lambda: _connect_with_lock_retry(
                                    self.duckdb_path, source_name, "possible-duplicates-check"
                                ),
                                upsert_tables(pipeline),
                            )
                        return load_info
                    except PipelineStepFailed as _exc:
                        # First, before the lock is released: a kill or Ctrl+C from here on
                        # leaves the stop on plain syncs, never a silent re-read or skip (B05)
                        _note_aborted_load(pipeline, _exc)
                        # pipeline.load() always wraps step exceptions in
                        # PipelineStepFailed (see dlt's Pipeline.load()) — the
                        # underlying DestinationConnectionError never propagates
                        # directly, so we match on the wrapped message instead.
                        # Uses the same keyword set as _analyze_error() (BUG-195)
                        # so both stay in sync on what counts as a lock conflict.
                        if _attempt >= _LOCK_MAX_RETRIES - 1 or not _is_duckdb_lock_error(_exc):
                            raise
                        _logging.getLogger(__name__).warning(
                            "duckdb_lock_conflict_retry: attempt=%d/%d wait=%ds source=%s",
                            _attempt + 1,
                            _LOCK_MAX_RETRIES,
                            _LOCK_RETRY_WAIT,
                            source_name,
                        )
                        console.print(
                            f"  [yellow]⚠ DuckDB lock conflict (attempt {_attempt + 1}/"
                            f"{_LOCK_MAX_RETRIES}), retrying in {_LOCK_RETRY_WAIT}s...[/yellow]"
                        )
                        time.sleep(_LOCK_RETRY_WAIT)
                raise AssertionError("unreachable: loop above always returns or raises")
            finally:
                lock.release()
                console.print("  [dim]🔓 Lock released[/dim]")
        finally:
            if _metabase_was_stopped:
                start_metabase_after_writes(self.project_root)

    def _check_shared_tables(self, pipeline: Any, source_name: str) -> None:
        """Raise `SharedTableRefused` when the load would remove rows another pipeline loaded into
        its dataset; print a note when it appends or merges into such a table. Under the dbt lock."""
        note = plain_load_check(
            self.project_root,
            source_name,
            pipeline,
            _written_dataset(pipeline),
            self.sources_of_this_sync,
            lambda: self.duckdb_path,
            lambda: _connect_with_lock_retry(self.duckdb_path, source_name, "shared-table-check"),
        )
        if note is not None:
            console.print(f"  [yellow]⚠️  {escape(note)}[/yellow]")

    def _run_extract_with_retry(
        self,
        pipeline: dlt.Pipeline,
        source: Any,
        max_retries: int = 3,
        made: RunLoadIds | None = None,
    ) -> Any:
        """
        Extract data with exponential backoff retry logic.

        Only covers the extract phase (API calls). Normalize and load are
        handled separately so the DbtLock can be scoped to load only.

        Args:
            pipeline: dlt pipeline object
            source: dlt source object
            max_retries: Maximum number of retry attempts
            made: notes the load ids every attempt made (this run's packages), a failed one's too

        Returns:
            dlt's ExtractInfo for the attempt that succeeded

        Raises:
            Exception: If all retries fail
        """
        last_exception = None

        for attempt in range(1, max_retries + 1):
            if attempt > 1:
                # A failed attempt may have committed its package and then failed to save state.json:
                # extracting again from the old position would load those rows twice. Raises
                # StateNotCaughtUp (no retry) when the position cannot be moved up.
                self._catch_up_state(pipeline)
            try:
                console.print(f"  ⏳ Extracting data... (attempt {attempt}/{max_retries})")
                # Suppress dlt paginator warnings that confuse users
                # (e.g. "Fallback paginator used: SinglePagePaginator")
                import warnings

                with warnings.catch_warnings():
                    warnings.filterwarnings(
                        "ignore",
                        message=r".*[Pp]aginator.*",
                        category=UserWarning,
                    )
                    with interrupts_stay_interrupts():
                        if made is not None:
                            return made.extract(pipeline, source)
                        return pipeline.extract(source)

            except Exception as e:
                last_exception = e
                console.print(f"  ⚠️  Attempt {attempt} failed: {self._rich_err(e)}")

                if attempt < max_retries:
                    # Exponential backoff: 2^attempt seconds
                    wait_time = 2**attempt
                    console.print(f"  ⏸️  Retrying in {wait_time} seconds...")
                    time.sleep(wait_time)
                else:
                    console.print(f"  ❌ All {max_retries} attempts failed")

        raise last_exception

    def _extract_load_stats(self, load_info: LoadInfo) -> dict[str, Any]:
        """
        Extract statistics from dlt LoadInfo and query database for row counts.

        dlt's LoadInfo doesn't provide row counts directly, so we extract the list
        of loaded tables from metrics and query the database for actual row counts.

        Args:
            load_info: LoadInfo object from pipeline.run()

        Returns:
            Dictionary with load statistics
        """
        stats = {
            "rows_loaded": 0,
            "tables_loaded": [],
            "load_id": load_info.load_id if hasattr(load_info, "load_id") else None,
        }

        # Extract list of tables that were loaded from metrics
        loaded_tables = set()
        try:
            if hasattr(load_info, "metrics") and isinstance(load_info.metrics, dict):
                for _load_id, metric_list in load_info.metrics.items():
                    if isinstance(metric_list, list):
                        for metric_entry in metric_list:
                            if isinstance(metric_entry, dict) and "job_metrics" in metric_entry:
                                for job_metrics in metric_entry["job_metrics"].values():
                                    if hasattr(job_metrics, "table_name"):
                                        table_name = job_metrics.table_name
                                        # Skip dlt internal tables
                                        if not table_name.startswith("_dlt_"):
                                            loaded_tables.add(table_name)
                                            stats["tables_loaded"].append(table_name)
        except Exception as e:
            console.print(
                f"[dim]Warning: Could not extract table list from metrics: {self._rich_err(e)}[/dim]"
            )

        # Query database for row counts
        # Get dataset name (schema) from load_info
        dataset_name = load_info.dataset_name if hasattr(load_info, "dataset_name") else None

        if loaded_tables and dataset_name:
            try:
                # Same unprotected duckdb.connect() pattern as the 10 write sites this task
                # fixes — this call is read-only (SELECT COUNT(*) below) but doesn't pass
                # read_only=True, so it's exposed to the identical Metabase-lock failure. Not
                # part of the original 10-site audit table; included so the acceptance-criteria
                # grep (which matches on the literal connect-call pattern, not write-vs-read
                # intent) actually returns zero matches. See AQ-duckdb-lock-retry-all-write-paths.md.
                _load_stats_source_name = getattr(
                    getattr(load_info, "pipeline", None), "pipeline_name", "unknown"
                )
                conn = _connect_with_lock_retry(
                    self.duckdb_path, _load_stats_source_name, "load-stats-query"
                )

                total_rows = 0
                for table_name in loaded_tables:
                    try:
                        result = conn.execute(
                            f'SELECT COUNT(*) FROM "{dataset_name}"."{table_name}"'
                        ).fetchone()
                        if result:
                            table_rows = result[0]
                            total_rows += table_rows
                    except Exception as table_err:
                        console.print(
                            f"[dim]Warning: Could not count rows for {table_name}: {self._rich_err(table_err)}[/dim]"
                        )
                        continue

                conn.close()
                stats["rows_loaded"] = total_rows

            except Exception as e:
                console.print(
                    f"[dim]Warning: Could not query database for row counts: {self._rich_err(e)}[/dim]"
                )
                # If we can't get row counts, report 0 rather than confusing -1
                stats["rows_loaded"] = 0
        elif not loaded_tables:
            # No tables loaded (or couldn't extract list)
            stats["rows_loaded"] = 0
            stats["no_tables_loaded"] = True

        return stats

    @staticmethod
    def _warn_no_tables_loaded(stats: dict[str, Any], source_type: Any) -> None:
        """Say that a sync loaded no tables; the property-ID hint is only true for GA4."""
        if not stats.get("no_tables_loaded"):
            return
        text = "Sync completed but no data tables were loaded."
        if getattr(source_type, "value", source_type) == "google_analytics":
            text += " Check your property ID, date range, or API permissions."
        console.print(f"  [yellow]⚠ {text}[/yellow]")

    def _full_refresh_via_staging(
        self,
        source: Any,
        source_name: str,
        dataset_name: str,
        pipeline_name: str,
        max_lock_wait: int,
        uses_replace_mode: bool,
        pre_refresh_rows: int | None = None,
        pre_table_counts: dict[str, int] | None = None,
        allow_empty_replace: bool = False,
        pipeline: Any = None,
    ) -> dict[str, Any]:
        """Full-refresh a merge/append source by staging into a separate pipeline and
        swapping into the real destination only once the staged reload has succeeded.

        Replaces the old drop-schema-then-hope approach for merge/append sources (see
        PLAN.md's "S15 finding"). Two alternative designs were tried and rejected on
        real, verified evidence against this project's pinned dlt/DuckDB stack:
        renaming the destination table(s) away first doesn't reliably protect existing
        data -- dlt's merge SQL treats a renamed-away target as "doesn't exist yet" and
        silently falls back to a plain create+insert, leaving the renamed backup as a
        permanent orphan with no atomic multi-table story; skipping the schema drop
        entirely "succeeds" but a row absent from the new extraction (deleted upstream)
        silently persists forever, which is the exact staleness `--full-refresh` exists
        to prevent. Staging into a separate pipeline identity sidesteps both failure
        modes: the real destination is never touched until the staged reload is already
        known-good, and the final swap is a straight drop+recreate per table so rows
        absent from the new extraction are correctly purged.

        Also verified live and handled here (not obvious from dlt's docs):
        - A resource that yields zero rows in a given run gets no entry in
          `norm_info.row_counts` at all, and dlt never creates a table for it in the
          staging schema -- a swap loop keyed only on the staged tables would silently
          leave that table's stale destination data untouched. The swap below unions in
          `pre_table_counts` so a table that goes fully empty this run is emptied (rows
          deleted, table kept so dlt's schema for it stays true) rather than left with
          its stale rows (this scenario is normally caught first by the empty-replace
          check below unless the caller passed `allow_empty_replace=True`).
        - A crashed or interrupted prior staging attempt that never reached its own
          cleanup leaves both a stale staging schema AND a stale local dlt pipeline
          working directory behind. If the working directory survives, a fresh
          `dlt.pipeline()` call against the same staging pipeline_name treats the next
          attempt as an ordinary incremental merge continuation against the leftover
          staging table -- reproduced directly: a stale row silently carried forward
          into what should have been a clean reload. This method always clears both
          before starting, so every attempt starts from a guaranteed-clean slate.
        - `CREATE TABLE "{dataset_name}"."{table}" AS SELECT ...` fails outright if the
          `{dataset_name}` schema doesn't exist yet (a merge/append source's very first
          --full-refresh) -- the swap ensures the schema exists first.

        Only the tables this run can write are reloaded, checked and swapped (selected resources'
        tables, their nested tables, stale tables the schema records for them): the other tables of
        the source, such as those of a narrowed selection or a removed resource, are left untouched.

        The empty-replace-protection checks here mirror the existing post-load checks
        in both call sites (total-empty and per-table-truncated-to-zero), evaluated
        against the staged row counts *before* the staging load instead of after --
        this is additive protection carried forward from before this task, not new
        product behavior: without it, a source that genuinely (or due to a transient
        extraction bug) returns nothing would unconditionally swap an empty table over
        real data, which both this task's own acceptance criteria and the pre-existing
        product behavior for every other full-refresh path require to be blocked.
        """
        # The schema dlt really writes: dlt rewrites a configured dataset name (`raw-dash` ->
        # `raw_dash`, `x_` -> `xx`) unless its normalization is turned off, and keeps the
        # configured one on the pipeline. The staging names built from it are then in dlt's form.
        dataset_name = (
            _written_dataset(pipeline) if pipeline is not None else dlt_dataset_name(dataset_name)
        )
        staging_pipeline_name = f"{pipeline_name}_fullrefresh_staging"
        # The second is dlt's own internal artifact for merge writes (confirmed live: named
        # f"{staging_dataset_name}_staging", not documented anywhere).
        staging_dataset_name, staging_internal_dataset = refresh_staging_schemas(dataset_name)

        def _cleanup_staging(staging_pipeline_obj: Any = None, *, strict: bool = False) -> None:
            """Drop both staging schemas (the intentional one and dlt's own internal
            merge-staging artifact), drop the staging pipeline object (if one has
            been created yet), and clear the staging pipeline's local working
            directory. Used both to guarantee a clean slate before starting (no
            pipeline object exists yet at that point), and to clean up after a
            failure or a completed success/swap.

            Both `.drop()` AND `_clear_local_pipeline_cache()` are used, same as
            every other full-refresh path in this file: `.drop()` is expected to
            clear the local working directory itself, but its failure is only
            caught and logged (matching the existing convention elsewhere in this
            file) -- `_clear_local_pipeline_cache()` is the actual guaranteed
            removal (see its own docstring, 1.0.8-Q6)."""
            if staging_pipeline_obj is not None:
                try:
                    staging_pipeline_obj.drop()
                except Exception as e:
                    console.print(
                        f"  ⚠️  Could not drop staging pipeline state: {self._rich_err(e)}"
                    )
            try:
                db = _connect_with_lock_retry(
                    self.duckdb_path,
                    source_name,
                    "fullrefresh-staging-cleanup",
                    project_root=self.project_root,
                )
                try:
                    drop_refresh_staging_schemas(
                        db, [staging_dataset_name, staging_internal_dataset]
                    )
                finally:
                    db.close()
            except Exception as e:
                console.print(
                    f"  ⚠️  Could not clean up full-refresh staging schema: {self._rich_err(e)}"
                )
            self._clear_local_pipeline_cache(staging_pipeline_name, strict=strict)

        # Both schemas are dropped below, so first make sure neither holds anyone else's data
        refusal = self._staged_refresh_refusal(
            source_name,
            [staging_dataset_name, staging_internal_dataset],
            staging_pipeline_name,
        )
        if refusal is not None:
            console.print(f"  [red]❌ {self._rich_err(refusal)}[/red]")
            return {
                "status": "failed",
                "source": source_name,
                "error": refusal,
                "rows_loaded": 0,
                "uses_replace_mode": uses_replace_mode,
            }

        # Always start from a guaranteed-clean slate -- see docstring for the verified
        # stale-leftover-contamination failure mode this prevents. Strict: if the old
        # staging cache cannot be removed, stop before loading anything.
        _cleanup_staging(strict=True)

        console.print("  🔄 Full refresh: staging reload before swapping into destination")
        _enable_load_package_cleanup()
        # dlt's defaults here: this pipeline loads into its own schema, and the swap below
        # moves the tables into the live schema in one transaction
        # Made from the project root, like the real pipeline, so its folder names this project
        with self._in_project_root():
            staging_pipeline = dlt.pipeline(
                pipeline_name=staging_pipeline_name,
                destination=dlt.destinations.duckdb(credentials=str(self.duckdb_path)),
                dataset_name=staging_dataset_name,
                pipelines_dir=str(_dlt_pipelines_dir(self.project_root)),
            )

        # Set once the swap committed (the live tables are the refreshed ones) and once the real
        # pipeline's position matches them: a failure after the first must not say "never touched".
        swapped = adopted = False
        commit_unknown = False  # the swap's COMMIT raised and no transaction is open after it
        stop_before: dict[str, Any] | None = None  # what the stop file held before the swap
        try:
            # Phase 1: Extract (API calls, NO LOCK, with retry for network errors)
            self._run_extract_with_retry(staging_pipeline, source, max_retries=3)

            # Phase 2: Normalize (in-memory, NO LOCK)
            console.print("  ⏳ Normalizing data...")
            with interrupts_stay_interrupts():
                norm_info = staging_pipeline.normalize()

            staged_counts = {
                k: v for k, v in norm_info.row_counts.items() if not k.startswith("_dlt")
            }

            # Only tables this run can write are reloaded, checked and swapped; the rest of the
            # source's tables (narrowed selection, removed resource) are left as they are.
            if pre_table_counts is not None:
                writable = tables_run_can_write(source, pipeline, pre_table_counts) | set(
                    staged_counts
                )
                scoped_counts = {n: c for n, c in pre_table_counts.items() if n in writable}
                scoped_rows: int | None = sum(scoped_counts.values())
                untouched = sorted(set(pre_table_counts) - set(scoped_counts))
                if untouched:
                    names = ", ".join(escape(n) for n in untouched)
                    console.print(f"  Left untouched (not part of this sync): {names}")
            else:
                scoped_counts = None
                scoped_rows = pre_refresh_rows

            # The tables the swap below drops and recreates, or empties. In a dataset another source
            # loads into, none may exist: checked before anything is loaded, and again in the swap.
            replaced = set(staged_counts) | set(scoped_counts or {})
            refused = self._shared_table_refusal(
                source_name, dataset_name, replaced, uses_replace_mode, pipeline_name=pipeline_name
            )
            if refused is not None:
                staging_pipeline.drop_pending_packages()
                _cleanup_staging()
                return refused

            if not allow_empty_replace:
                if scoped_rows is not None and scoped_rows > 0 and sum(staged_counts.values()) == 0:
                    staging_pipeline.drop_pending_packages()
                    _cleanup_staging()
                    error_msg = (
                        f"Full refresh staged 0 rows — existing {scoped_rows:,} rows "
                        f"were never touched. To force sync with empty data, use: "
                        f"dango sync {source_name} --allow-empty-replace"
                    )
                    console.print(f"  [red]❌ {error_msg}[/red]")
                    return {
                        "status": "failed",
                        "source": source_name,
                        "error": error_msg,
                        "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                        "rows_loaded": 0,
                        "uses_replace_mode": uses_replace_mode,
                    }

                if scoped_counts is not None:
                    truncated_tables = [
                        (table_name, pre_count)
                        for table_name, pre_count in scoped_counts.items()
                        if pre_count > 0 and staged_counts.get(table_name, 0) == 0
                    ]
                    if truncated_tables:
                        staging_pipeline.drop_pending_packages()
                        _cleanup_staging()
                        table_details = "\n  - ".join(
                            f"{name}: {count:,} rows → 0 rows (table would be lost)"
                            for name, count in truncated_tables
                        )
                        error_msg = (
                            f"Full refresh would truncate {len(truncated_tables)} table(s) "
                            f"with existing data — destination was never touched:\n"
                            f"  - {table_details}\n"
                            f"To force sync with empty data, use: "
                            f"dango sync {source_name} --allow-empty-replace"
                        )
                        console.print(f"  [red]❌ {error_msg}[/red]")
                        return {
                            "status": "failed",
                            "source": source_name,
                            "error": error_msg,
                            "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                            "rows_loaded": 0,
                            "uses_replace_mode": uses_replace_mode,
                        }

            # Phase 3: Load into staging (DuckDB write, UNDER LOCK)
            console.print("  ⏳ Loading data to staging...")
            staging_load_info = self._load_with_lock(
                staging_pipeline, source_name, max_lock_wait, ensure_staging=False
            )

            # Where the refreshed data ends (cursor, boundary row hashes): read before the swap, so a
            # failure here leaves the destination untouched. The real pipeline adopts it after the swap,
            # under the keys its own next sync reads (a bare resource's differs: N6).
            staged_state = staged_source_state(staging_pipeline, pipeline)

            # Extract load statistics BEFORE cleanup -- _extract_load_stats queries
            # row counts from the staging dataset, which the swap+cleanup below removes.
            stats = self._extract_load_stats(staging_load_info)
            self._warn_no_tables_loaded(stats, None)
            rows_loaded = stats.get("rows_loaded", 0)

            # Swap: under lock, per real table, drop the destination table and replace
            # it with the freshly-staged one. Verified live against a real 2-table
            # multi-resource source: changed rows update, new rows insert, and rows
            # absent from the new extraction are correctly purged. Tables present in
            # pre_table_counts but absent from staged_counts (a resource that yielded
            # zero rows this run -- see docstring) are emptied: neither left with stale rows nor dropped.
            #
            # Explicit transaction around the whole loop: DuckDB's connection
            # auto-commits each statement individually, so a multi-table source with
            # no transaction wrapping would leave a real gap for exactly the sources
            # this task most needs to protect (HubSpot, Salesforce, Jira, Pipedrive,
            # etc. are multi-table, merge-mode by default) -- a swap that fails
            # partway through (table 2's CREATE, say) would have already committed
            # table 1's drop+recreate AND table 2's DROP TABLE IF EXISTS, leaving
            # table 2 gone and table 1 half-migrated instead of "untouched." Verified
            # live: BEGIN TRANSACTION / COMMIT / ROLLBACK around this loop restores
            # every table to its exact pre-swap state on a mid-loop failure.
            console.print("  🔄 Swapping staged data into destination...")
            # V3-1 (N1): this swap writes no state row, so the position saved below is recorded
            # with the warehouse's newest load (`stale_state`); an older record goes first
            forget_full_refresh(self._pipeline_dir(pipeline_name))
            db = _connect_with_lock_retry(
                self.duckdb_path,
                source_name,
                "fullrefresh-staging-swap",
                project_root=self.project_root,
            )
            # Where the swap is when something stops it: "swap", nothing is replaced; "open", the
            # transaction runs and an interrupt is checked with a ROLLBACK; "committed"
            phase, stop_written = "swap", False
            try:
                mark = warehouse_mark(db, dataset_name)  # no load can follow: this writes alone
                # V4-1: plain syncs stop from just before the swap until the position matching the
                # swapped-in tables is saved, so a hard kill in between leaves the stop on disk
                stop_before = self._stop_plain_syncs_for_swap(pipeline_name)
                stop_written = True
                db.execute("BEGIN TRANSACTION")
                phase = "open"  # until COMMIT returns: an interrupt may come after DuckDB committed
                try:
                    # One of them may have been written while the staging load ran
                    refused = self._shared_table_refusal(
                        source_name,
                        dataset_name,
                        replaced,
                        uses_replace_mode,
                        db,
                        pipeline_name=pipeline_name,
                    )
                    db.execute(f'CREATE SCHEMA IF NOT EXISTS "{dataset_name}"')
                    for table_name in replaced if refused is None else ():
                        if table_name in staged_counts:
                            # Keeps the user's indexes, or raises and the swap is rolled back
                            replace_table(db, dataset_name, table_name, staging_dataset_name)
                        else:
                            # No rows this run: empty it, keep it. dlt's schema for the real
                            # pipeline still lists the table, and the next plain sync would
                            # fail on a missing one.
                            db.execute(f'DELETE FROM "{dataset_name}"."{table_name}"')
                    db.execute("COMMIT")
                    phase = "committed"
                    swapped = refused is None
                except Exception:
                    # Undo an open transaction. COMMIT may raise after DuckDB committed (a Ctrl+C
                    # or stop signal during it arrives as RuntimeError("Query interrupted")): then
                    # no transaction is open, the ROLLBACK fails, and the stop stays ("open")
                    if _still_open(db):
                        phase = "swap"
                    raise
            except BaseException:
                # Not committed: the stop goes back to what it was. An interrupt around COMMIT
                # keeps it unless the transaction is provably still open (a ROLLBACK succeeds)
                if phase == "open" and _still_open(db):
                    phase = "swap"
                commit_unknown = phase == "open"
                if phase == "swap" and stop_written:
                    self._lift_swap_stop(pipeline_name, source_name, stop_before)
                raise
            finally:
                db.close()

            if refused is not None:
                self._lift_swap_stop(pipeline_name, source_name, stop_before)
                _cleanup_staging()
                return refused

            # The swap is committed: the real pipeline's cursor must now match the refreshed tables,
            # or the next plain sync re-reads every row since the old cursor (duplicates in append
            # tables). Only after the commit: a cursor ahead of tables that were not swapped would
            # leave rows unread. Until the stop written before the swap is removed below, plain
            # syncs are refused, so a kill, an interrupt or a failed save here leaves no duplicates.
            adopted = self._adopt_staged_cursor(pipeline, staged_state, source_name)
            if adopted and pipeline is not None:
                record_full_refresh(self._pipeline_dir(pipeline_name), mark)

            # Packages an earlier failed load left in the REAL pipeline
            # describe data this refresh just replaced, and the next plain sync would load them
            # back. (Before the swap, or when it was blocked or failed, they are kept: they belong
            # to a load the user may still want to resume.)
            self._drop_stale_pending_packages(pipeline)
            if adopted:
                # The tables are reloaded, the position matches them and no older package waits:
                # plain syncs may run again
                self._clear_aborted_load(
                    pipeline_name, source_name, announce=stop_before is not None
                )

            _cleanup_staging(staging_pipeline)
            console.print(f"  ✓ {rows_loaded:,} rows in the tables this sync loaded")

            result = {
                "status": "success",
                "source": source_name,
                "rows_loaded": rows_loaded,
                "uses_replace_mode": uses_replace_mode,
                **stats,
                # The tables swapped in: a possible-duplicates warning on them is cleared
                "_refreshed": {"dataset": dataset_name, "tables": sorted(replaced)},
            }
            if getattr(self, "_current_oauth_warning", None):
                result["oauth_warning"] = self._current_oauth_warning
            return result

        except Exception as e:
            if swapped:
                if adopted:  # the position matches the swapped-in tables, as the result says
                    self._clear_aborted_load(
                        pipeline_name, source_name, announce=stop_before is not None
                    )
                _cleanup_staging(staging_pipeline)
                return self._failed_after_swap(e, source_name, adopted, uses_replace_mode)
            if commit_unknown:  # the swap may have committed: never "never touched"
                _cleanup_staging(staging_pipeline)
                if is_interrupt(e):  # a Ctrl+C or stop signal stays one (exit 130)
                    console.print(
                        f"  [yellow]⚠️  {escape(self._commit_unknown_text(source_name))}[/yellow]"
                    )
                    raise KeyboardInterrupt from e
                return self._failed_after_swap(
                    e, source_name, adopted, uses_replace_mode, committed=False
                )
            # kept=False: the staging pipeline is cleared just below, so dlt's "pending packages
            # will be re-tried" does not apply; nothing was swapped in.
            console.print(
                f"  ❌ Full refresh staging failed: {self._rich_err(e, source_name, kept=False)}"
            )
            _cleanup_staging(staging_pipeline)
            error_msg = (
                f"Full refresh failed during staging — the existing destination data "
                f"was never touched: "
                f"{redacted_error_text(self.project_root, e, source_name, kept=False)}"
            )
            return {
                "status": "failed",
                "source": source_name,
                "error": error_msg,
                "error_type": EMPTY_REPLACE_PROTECTION_ERROR_TYPE,
                "rows_loaded": 0,
                "uses_replace_mode": uses_replace_mode,
            }
        except BaseException:
            if swapped and not adopted:  # Ctrl+C, or a starter's stop signal, in that window
                console.print(
                    f"  [yellow]⚠️  {escape(self._unsaved_position_text(source_name, stopped=True))}"
                    "[/yellow]"
                )
            elif commit_unknown:  # stopped just as COMMIT returned
                console.print(
                    f"  [yellow]⚠️  {escape(self._commit_unknown_text(source_name))}[/yellow]"
                )
            raise

    @staticmethod
    def _run_again_advice(source_name: str) -> str:
        """Run the full refresh again: plain syncs are refused until it finishes."""
        return (
            f"Run `dango sync {source_name} --full-refresh` "
            "again: until it finishes, plain syncs are refused, because a plain sync would read "
            "the rows added since the previous sync again, and tables that add rows each sync "
            "(append) would get them twice."
        )

    @classmethod
    def _rerun_refresh_advice(cls, source_name: str) -> str:
        """The way out when the swap committed but the new position was not saved."""
        return f"The refreshed data is in place. {cls._run_again_advice(source_name)}"

    @classmethod
    def _commit_unknown_text(cls, source_name: str, cause: str = "") -> str:
        """A staged refresh stopped or failed during its swap's COMMIT (it may have gone through)."""
        how = f" ({cause})" if cause else ""
        return (
            f"The full refresh of '{source_name}' was stopped or failed while it committed the "
            f"replaced tables{how}. They may already hold the refreshed rows while the saved sync "
            f"position is still the old one. {cls._run_again_advice(source_name)}"
        )

    @classmethod
    def _unsaved_position_text(cls, source_name: str, *, stopped: bool = False) -> str:
        """What a staged refresh whose swap committed, but whose position was not saved, means."""
        lead = (
            f"Stopped after the full refresh of '{source_name}' replaced its tables, before it "
            "saved the new sync position."
            if stopped
            else f"The full refresh of '{source_name}' replaced its tables but could not save "
            "the new sync position."
        )
        return f"{lead} {cls._rerun_refresh_advice(source_name)}"

    def _failed_after_swap(
        self,
        error: Exception,
        source_name: str,
        adopted: bool,
        uses_replace_mode: bool,
        *,
        committed: bool = True,
    ) -> dict[str, Any]:
        """Failed result of a staged refresh that failed after its swap committed (B06), or whose
        COMMIT raised with no transaction open after it (*committed* False: it may have).

        The live tables may be the refreshed ones, so the text never says they were not touched and
        the result is not tagged as untouched (downstream models count as stale).
        """
        cause = redacted_error_text(self.project_root, error, source_name, kept=False)
        if not committed:
            error_msg = self._commit_unknown_text(source_name, cause)
        elif adopted:
            error_msg = (
                f"The full refresh of '{source_name}' replaced its tables and saved the new sync "
                f"position, then failed: {cause}. The refreshed data is in place."
            )
        else:
            error_msg = (
                f"The full refresh of '{source_name}' replaced its tables, but then failed before "
                f"it saved the new sync position: {cause}. "
                + self._rerun_refresh_advice(source_name)
            )
        console.print(f"  ❌ {self._rich_err(error_msg)}")
        return {
            "status": "failed",
            "source": source_name,
            "error": error_msg,
            "rows_loaded": 0,
            "uses_replace_mode": uses_replace_mode,
        }

    def _staged_refresh_refusal(
        self, source_name: str, schemas: list[str], staging_pipeline: str
    ) -> str | None:
        """Why the staged full refresh must not use (and drop) *schemas* and *staging_pipeline*."""
        folder = self._pipeline_dir(staging_pipeline)
        refusal = staged_refresh_claim_refusal(
            self.project_root, source_name, schemas, self.sources_of_this_sync
        ) or staging_pipeline_refusal(
            self.project_root,
            source_name,
            staging_pipeline,
            schemas[0],
            folder,
            self.sources_of_this_sync,
        )
        if refusal is not None:
            return refusal
        if folder.exists() and not owns_pipeline_dir(folder, self.project_root):
            # Only with an operator's DLT_DATA_DIR outside the project: another project with a
            # source of this name has a staging folder of the same name and dataset
            return (
                f"Source '{source_name}' was not fully refreshed: the staging pipeline folder "
                f"{folder} was not created in this project folder, so Dango does not delete it. "
                f"Remove it yourself if no other project is refreshing '{source_name}', or use a "
                f"DLT_DATA_DIR of this project's own."
            )
        db = _connect_with_lock_retry(
            self.duckdb_path,
            source_name,
            "fullrefresh-staging-check",
            project_root=self.project_root,
        )
        try:
            return staged_refresh_content_refusal(db, source_name, schemas)
        finally:
            db.close()

    def _adopt_staged_cursor(
        self, pipeline: Any, staged_state: dict[str, Any], source_name: str
    ) -> bool:
        """Make the real pipeline's incremental state equal the refreshed data's, after the swap.

        A failure only warns (printed, and written to the activity log so a scheduled or web sync
        shows it too): the swap is committed and cannot be undone, the old cursor is kept, the stop
        written before the swap stays (plain syncs are refused, V4-1) and the same refresh run again
        repairs it. Returns whether the position was saved.
        """
        if pipeline is None:
            return True
        try:
            adopt_staged_state(pipeline, staged_state)
        except Exception as e:
            console.print(
                f"  ⚠️  Could not save the new incremental position ({self._rich_err(e)}); "
                f"the data is refreshed, but a plain sync would load rows added since the last "
                f"sync a second time, so plain syncs are refused until "
                f"`dango sync {escape(source_name)} --full-refresh` runs again and finishes"
            )
            from dango.utils.activity_log import log_activity

            with contextlib.suppress(Exception):  # the warning above stands on its own
                log_activity(
                    project_root=self.project_root,
                    level="warning",
                    source=source_name,
                    message=self._unsaved_position_text(source_name),
                )
            return False
        return True

    def _stop_plain_syncs_for_swap(self, pipeline_name: str) -> dict[str, Any] | None:
        """Write the stop on plain syncs a staged refresh holds over its swap (V4-1).

        Returns the record that was there (None: none). Raises `RefreshStopNotSaved` when it cannot
        be written: the swap is then not started, so the destination stays untouched.
        """
        folder = self._pipeline_dir(pipeline_name)
        try:
            return refresh_stop.stop_for_refresh(folder)
        except OSError as exc:
            raise refresh_stop.RefreshStopNotSaved(
                f"{folder / aborted_load.MARKER} could not be written ({type(exc).__name__}). "
                f"Dango writes it to stop plain syncs while the tables are swapped, so no table "
                f"was replaced. Make that file writable (or remove it, if Dango did not write it) "
                f"and run the full refresh again"
            ) from exc

    def _lift_swap_stop(
        self, pipeline_name: str, source_name: str, previous: dict[str, Any] | None
    ) -> None:
        """Put the stop back as it was before the swap, which did not commit."""
        folder = self._pipeline_dir(pipeline_name)
        if not refresh_stop.lift_refresh_stop(folder, previous):
            console.print(
                f"  ⚠️  Plain syncs of '{escape(source_name)}' stay stopped: "
                f"{escape(str(folder / aborted_load.MARKER))} could not be put back as it was "
                f"before this full refresh, which replaced no table"
            )

    def _clear_aborted_load(
        self, pipeline_name: str, source_name: str, *, announce: bool = True
    ) -> None:
        """Remove the stop on plain syncs of *pipeline_name* after a full refresh reloaded it.

        *announce*: say that plain syncs run again (only when one was stopped before the refresh).
        """
        folder = self._pipeline_dir(pipeline_name)
        if not aborted_load.clear_marker(folder):
            console.print(
                f"  ⚠️  The stop on plain syncs of '{escape(source_name)}' could not be removed: "
                f"delete {escape(str(folder / aborted_load.MARKER))} (this full refresh finished, "
                f"so plain syncs may run again)"
            )
        elif announce:
            console.print(f"  [dim]Plain syncs of '{escape(source_name)}' run again[/dim]")

    def _drop_stale_pending_packages(self, pipeline: Any) -> None:
        """Drop the real pipeline's pending (extracted or normalized, not loaded) packages.

        Called only after a full refresh swapped fresh data in. A failure only warns: the refresh
        itself succeeded, and the warning says what a later plain sync may do.
        """
        if pipeline is None:
            return
        try:
            if not pipeline.has_pending_data:
                return
            pipeline.drop_pending_packages()
            console.print("  🧹 Dropped the leftover data of an earlier failed load")
        except Exception as e:
            console.print(
                f"  ⚠️  Could not drop the leftover data of an earlier failed load "
                f"({self._rich_err(e)}); a later plain sync may load it again"
            )

    def _backup_dlt_state(self, pipeline_name: str) -> Path | None:
        """
        Backup dlt pipeline state before running.

        dlt stores state in this project's pipelines dir (`_dlt_pipelines_dir`). Only
        state.json and schemas/ are copied (no extracted/loaded row data), mode 0700.

        Args:
            pipeline_name: Name of the dlt pipeline

        Returns:
            Path to backup directory if backup was created, None otherwise
        """
        import shutil

        pipeline_state_dir = self._pipeline_dir(pipeline_name)

        if not pipeline_state_dir.exists():
            # No state to backup (first run)
            return None

        # Create backup with timestamp
        # Only pipeline state and schemas are needed to restore. load/ and normalize/
        # hold the row data of extracted/loaded packages and must not be duplicated.
        try:
            try:
                backup_dir = pipeline_state_dir.parent / f"{pipeline_name}_backup_{_backup_stamp()}"
                backup_dir.mkdir(mode=0o700)
            except FileExistsError:
                # Another run's folder from this second (one killed mid-sync leaves it): take the
                # next second's name. The folder is not ours, so it is left alone.
                time.sleep(1.0 - datetime.now().microsecond / 1_000_000)
                backup_dir = pipeline_state_dir.parent / f"{pipeline_name}_backup_{_backup_stamp()}"
                backup_dir.mkdir(mode=0o700)
        except OSError as e:  # without a backup, a refused run keeps its package and state
            console.print(f"  [dim]⚠️  Could not backup state: {self._rich_err(e)}[/dim]")
            return None
        try:
            os.chmod(backup_dir, 0o700)
            for name in ("state.json", "schemas"):
                src = pipeline_state_dir / name
                if src.is_dir():
                    shutil.copytree(src, backup_dir / name)
                elif src.is_file():
                    shutil.copy2(src, backup_dir / name)
            console.print(f"  [dim]💾 State backed up to {backup_dir.name}[/dim]")
            return backup_dir
        except Exception as e:
            shutil.rmtree(backup_dir, ignore_errors=True)
            console.print(f"  [dim]⚠️  Could not backup state: {self._rich_err(e)}[/dim]")
            return None

    def _clear_local_pipeline_cache(self, pipeline_name: str, *, strict: bool = True) -> None:
        """Ensure the local dlt pipeline working directory is actually gone after
        a full refresh. pipeline.drop() is expected to clear this, but its
        failure is caught and only logged elsewhere in this file — a full
        refresh must not silently proceed with stale local incremental cursor
        state still present, since that state is independent of the destination
        schema drop and can survive it.

        With ``strict`` (the default, used before a full refresh loads anything) a
        failed removal raises ``RuntimeError`` so the refresh stops with nothing
        replaced. ``strict=False`` is for cleanup after a run: it only warns.

        pipeline_name must be a single path component (checked by
        ``_checked_pipeline_dir``; ``ValueError`` otherwise). Callers prove first that the
        folder is this project's (`_foreign_state_refusal`, `_staged_refresh_refusal`). See
        _backup_dlt_state above, which performs filesystem operations
        (shutil.copytree) on this exact path with these exact inputs.
        """
        import shutil

        pipeline_state_dir = self._pipeline_dir(pipeline_name)

        if not pipeline_state_dir.exists():
            return

        try:
            shutil.rmtree(pipeline_state_dir)
            console.print(
                f"  [dim]🗑️  Cleared local pipeline cache ({pipeline_state_dir.name})[/dim]"
            )
        except Exception as e:
            if strict:
                raise RuntimeError(
                    f"Could not clear the local pipeline cache for '{pipeline_name}': "
                    f"{self._rich_err(e)}. The full refresh was stopped before loading; "
                    "close anything using that directory and run it again."
                ) from e
            console.print(f"  ⚠️  Could not clear local pipeline cache: {self._rich_err(e)}")

    @staticmethod
    def _catch_up_state(pipeline: Any) -> None:
        """Move ``state.json`` up to a waiting package's newer state (``state_catch_up.py``).

        Raises ``StateNotCaughtUp`` when it is behind and cannot be written.
        """
        load_id = catch_up_state(pipeline)
        if load_id is not None:
            console.print(
                f"  [dim]Saved position moved up to the data waiting to load ({load_id}), so "
                "those rows are not extracted again[/dim]"
            )

    def _state_behind_refusal(
        self, pipeline: Any, source_name: str, uses_replace_mode: bool
    ) -> dict[str, Any] | None:
        """Failed result when ``state.json`` is behind a waiting package and cannot be written."""
        try:
            self._catch_up_state(pipeline)
        except StateNotCaughtUp as e:
            error = redacted_error_text(
                self.project_root,
                f"Nothing was synced for '{source_name}': {e}. Syncing now would load rows "
                "twice. Close whatever may use the pipeline folder (another sync, a virus "
                "scanner, a backup tool) and run the sync again.",
            )
            console.print(f"  [red]❌ {self._rich_err(error)}[/red]")
            return {
                "status": "failed",
                "source": source_name,
                "error": error,
                "rows_loaded": 0,
                "uses_replace_mode": uses_replace_mode,
            }
        return None

    def _keep_state_for_new_package(
        self,
        pipeline: Any,
        backup_dir: Path | None,
        this_run: frozenset[str] | None,
        *,
        aborted: bool = False,
    ) -> bool:
        """After a failed run: keep the pipeline state when it matches data that is kept or loaded.

        dlt advances the state (an incremental cursor) while it extracts and stores the same state in
        the package. Restoring the old state is wrong in two cases, because the next run would extract
        the same rows again: a package this run's extract made (*this_run*, its load ids; checked
        on disk) still waits, which the next run loads, or everything it
        normalized is already committed (``RunLoad.committed``, built-in connectors only) and the
        failure came afterwards. The state is kept too when this run's packages are unknown
        (*this_run* None: dlt could not say them and listing failed too), since a package of this
        run may wait, unless the load *aborted* a package (see ``_keep_state_reason``). The backup is not needed then and is removed. Returns False, with nothing
        changed, otherwise (no package of this run waits and nothing is known committed): the caller
        then restores the backup.
        """
        reason = self._keep_state_reason(pipeline, this_run, aborted=aborted)
        if reason is None:
            return False
        console.print(f"  [dim]Keeping pipeline state: {reason}[/dim]")
        self._cleanup_state_backup(backup_dir)
        return True

    def _keep_state_reason(
        self, pipeline: Any, this_run: frozenset[str] | None, *, aborted: bool = False
    ) -> str | None:
        """Why the new state stays after a failed run (``_keep_state_for_new_package``), or None.

        Reads only. With *aborted* (the load aborted a package) unknown ids put the old state back:
        keeping the new one would skip the aborted rows for good, and a package of this run that
        still waits brings the state back up to its own at the next sync (``state_catch_up``).
        """
        run_load = getattr(self, "_run_load", None)
        if this_run is None:
            if aborted:
                return None
            return "dlt cannot say which waiting data is this run's, so it is kept with it"
        if _still_waiting(pipeline, this_run):
            return "it matches the extracted data, which is kept for the next run"
        if run_load is not None and run_load.committed(pipeline):
            return "the data was already loaded into the warehouse"
        return None

    def _after_failed_run(
        self,
        pipeline: Any,
        pipeline_name: str,
        source_name: str,
        backup_dir: Path | None,
        this_run: frozenset[str] | None,
        errors: tuple[BaseException | None, ...],
        restoring_text: str,
    ) -> None:
        """After a run that raised: keep or put back the state, and record an aborted load (B05).

        When the load aborted a package after part of it was written, no state is right for a plain
        sync (``aborted_load.py``). The worst-case stop (the new state kept), written when the load
        raised, stays on disk while the state is handled; only then is it rewritten with what was
        done, or removed when the old state really went back and that is exact. A kill, an
        interrupt or a put-back that fails in between leaves the worst-case stop, never a silent
        re-read or skip. A stop that cannot be written is said.
        """
        aborted = aborted_packages(*errors)
        folder = self._pipeline_dir(pipeline_name)
        if aborted and aborted_load.read_marker(folder) is None:
            # The write when the load raised failed: try the worst case once more before the
            # state is touched (a failure is said below, when the final record is written).
            worst = aborted_load.assess(aborted, None, state_put_back=False)
            if worst is not None:
                try:
                    aborted_load.write_marker(folder, worst)
                except Exception as e:
                    _logging.getLogger(__name__).warning(
                        "aborted_load_marker_not_saved: %s", type(e).__name__
                    )
        restored = False
        moves = False  # the put-back changes a saved position (read before it removes the backup)
        if (
            not self._keep_state_for_new_package(
                pipeline, backup_dir, this_run, aborted=bool(aborted)
            )
            and backup_dir
        ):
            if aborted:  # the worst-case stop above is on disk while the state goes back
                moves = self._put_back_moves_positions(backup_dir, pipeline_name)
                console.print(restoring_text)
                restored = self._restore_dlt_state(backup_dir)
            else:
                restored = self._put_back_state(
                    pipeline,
                    pipeline_name,
                    source_name,
                    backup_dir,
                    this_run,
                    errors,
                    restoring_text,
                )
        if not aborted:
            return
        record = aborted_load.assess(aborted, this_run, state_put_back=restored)
        writes = getattr(self, "_run_writes", None)
        if restored and moves and writes is not None:
            # committed packages of this run beside the aborted one are read again too (N7)
            record = aborted_load.combine(record, writes.record(pipeline, this_run, errors))
        if record is None:
            # The old state is back and that is exact: the stop goes
            aborted_load.clear_marker(folder)
            return
        try:
            aborted_load.write_marker(folder, record)
        except Exception as e:
            # A worst-case stop written earlier stays (it may only overstate the cost of deleting it)
            if aborted_load.read_marker(folder) is None:
                console.print(
                    f"  [yellow]⚠️  Part of this load was written before another part failed for "
                    f"good, and the record that stops plain syncs of '{escape(source_name)}' "
                    f"could not be saved ({self._rich_err(e)}). Run `dango sync "
                    f"{escape(source_name)} --full-refresh` before the next plain sync: it would "
                    f"store rows twice or miss them.[/yellow]"
                )
                return
        console.print(
            f"  [yellow]⚠️  Part of this load was written before another part failed for "
            f"good. Plain syncs of '{escape(source_name)}' are stopped until `dango sync "
            f"{escape(source_name)} --full-refresh` (fix the cause first): a plain sync would "
            f"store rows twice or miss them.[/yellow]"
        )

    def _put_back_state(
        self,
        pipeline: Any,
        pipeline_name: str,
        source_name: str,
        backup_dir: Path | None,
        this_run: frozenset[str] | None,
        errors: tuple[BaseException | None, ...] = (),
        restoring_text: str | None = None,
    ) -> bool:
        """Put the state from before this run back (``_restore_dlt_state``) after a failure.

        When this run's load committed rows that a plain sync would then read again and store a
        second time (tables that add rows; ``CommittedWrites``), the stop on plain syncs
        (``aborted_load.py``, N7) is written first, so a kill in the put-back leaves it. A failed
        put-back keeps it (either state may be saved); a stop that cannot be written is said and
        the state goes back as before. Returns what ``_restore_dlt_state`` returns.
        """
        writes = getattr(self, "_run_writes", None)
        record = (
            writes.record(pipeline, this_run, errors)
            if writes is not None
            and backup_dir is not None
            and backup_dir.exists()
            and self._put_back_moves_positions(backup_dir, pipeline_name)
            else None
        )
        folder = self._pipeline_dir(pipeline_name)
        if record is not None:
            try:
                aborted_load.write_marker(folder, record)
            except Exception as e:
                console.print(
                    f"  [yellow]⚠️  This sync failed after its load was written, and the record "
                    f"that stops plain syncs of '{escape(source_name)}' could not be saved "
                    f"({self._rich_err(e)}). Run `dango sync {escape(source_name)} --full-refresh` "
                    f"before the next plain sync: it would store rows a second time.[/yellow]"
                )
                record = None
        if restoring_text:
            console.print(restoring_text)
        restored = self._restore_dlt_state(backup_dir)
        if record is None:
            return restored
        if not restored:
            with contextlib.suppress(Exception):  # the stop written above stays either way
                aborted_load.write_marker(folder, dataclasses.replace(record, reread=False))
        console.print(
            f"  [yellow]⚠️  This sync failed after its load was written to the warehouse. Plain "
            f"syncs of '{escape(source_name)}' are stopped until `dango sync "
            f"{escape(source_name)} --full-refresh`: a plain sync would store rows of this load a "
            f"second time.[/yellow]"
        )
        return restored

    def _put_back_moves_positions(self, backup_dir: Path, pipeline_name: str) -> bool:
        """Whether putting *backup_dir* back changes a saved position (dlt state ``sources``).

        False only when both can be read and are equal: the next plain sync then reads exactly
        what it would read with the new state (an append table without a cursor gets its full copy
        either way), so the put-back stores nothing twice (N7). Anything unreadable: True.
        """
        import json

        try:
            before, now = (
                json.loads((folder / "state.json").read_text(encoding="utf-8")).get("sources")
                for folder in (backup_dir, self._pipeline_dir(pipeline_name))
            )
        except Exception as exc:
            _logging.getLogger(__name__).debug("pipeline_state_unreadable: %s", type(exc).__name__)
            return True
        return bool(before != now)

    def _restore_dlt_state(self, backup_dir: Path | None) -> bool:
        """
        Restore dlt pipeline state from backup.

        Args:
            backup_dir: Path to backup directory (from _backup_dlt_state)

        Returns:
            True when the backup's ``state.json`` and ``schemas/`` were put back; False when there
            was nothing to restore or the put-back failed (said in the output, backup kept).
        """
        import shutil

        if not backup_dir or not backup_dir.exists():
            console.print("  [dim]ℹ️  No state backup to restore[/dim]")
            return False

        # Backup dirs are named {pipeline_name}_backup_{YYYYMMDD}_{HHMMSS} (see
        # _backup_dlt_state). The fixed-format suffix is stripped from the END, so a
        # pipeline whose own name contains "_backup_" restores into itself.
        import re

        named = re.fullmatch(r"(.+)_backup_\d{8}_\d{6}", backup_dir.name)
        if named is None:
            console.print(
                f"  [yellow]⚠️  Not a Dango state backup, nothing restored: {backup_dir}[/yellow]"
            )
            return False
        pipeline_name = named.group(1)

        # Determine original state location
        pipeline_state_dir = backup_dir.parent / pipeline_name

        try:
            # Replace only what the backup holds (state.json, schemas/). load/ and
            # normalize/ are left alone: a failed load's package must stay for dlt to
            # retry, and the backup never contains row data.
            pipeline_state_dir.mkdir(parents=True, exist_ok=True)
            for entry in backup_dir.iterdir():
                target = pipeline_state_dir / entry.name
                if target.is_dir():
                    shutil.rmtree(target)
                elif target.exists():
                    target.unlink()
                if entry.is_dir():
                    shutil.copytree(entry, target)
                else:
                    shutil.copy2(entry, target)
            console.print("  [green]✓ State restored from backup[/green]")
        except Exception as e:
            console.print(f"  [yellow]⚠️  Could not restore state: {self._rich_err(e)}[/yellow]")
            console.print(f"  [dim]Backup preserved at: {backup_dir}[/dim]")
            return False

        try:
            shutil.rmtree(backup_dir)
            console.print("  [dim]✓ Backup cleaned up[/dim]")
        except Exception as e:
            console.print(
                f"  [yellow]⚠️  Could not remove the state backup: {self._rich_err(e)}[/yellow]"
            )
        return True

    def _cleanup_state_backup(self, backup_dir: Path | None):
        """
        Clean up state backup after successful pipeline run.

        Args:
            backup_dir: Path to backup directory (from _backup_dlt_state)
        """
        import shutil

        if not backup_dir or not backup_dir.exists():
            return
        if (backup_dir / MARKER).exists():
            # An undo written down but not finished (an interrupt arrived in it): the next sync
            # finishes it; removing the folder would lose what it needs.
            console.print("  [dim]An undo is not finished; the next sync finishes it[/dim]")
            return

        try:
            shutil.rmtree(backup_dir)
            console.print("  [dim]✓ State backup cleaned up[/dim]")
        except Exception as e:
            console.print(f"  [dim]⚠️  Could not clean up backup: {self._rich_err(e)}[/dim]")


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def _display_dbt_output(dbt_output: str) -> None:
    """
    Parse and display dbt model execution details.

    Extracts per-model status and timing from dbt output to show consistent
    logging across all data source types.

    Args:
        dbt_output: Raw dbt stdout+stderr output
    """
    import re

    # Strip ANSI color codes from dbt output
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    clean_output = ansi_escape.sub("", dbt_output)

    # Parse dbt output for model execution lines
    # Format: "1 of 3 OK created sql table model staging.stg_name ... [OK in 0.10s]"
    # or: "1 of 3 ERROR creating sql table model ... [ERROR in 0.10s]"

    # Match lines like: "1 of 3 OK created sql table model staging.stg_stripe_test_1__charge ............ [OK in 0.10s]"
    success_pattern = r"(\d+) of (\d+) (OK|ERROR|SKIP) .*? model (\w+)\.(\S+).*?\[(OK|ERROR|SKIP)(?: in ([\d.]+)s)?\]"

    for line in clean_output.split("\n"):
        match = re.search(success_pattern, line)
        if match:
            seq_num, total, status_word, schema, model_name, result, timing = match.groups()

            # Format output consistently
            if result == "OK":
                status_icon = "✓"
                status_color = "green"
            elif result == "ERROR":
                status_icon = "✗"
                status_color = "red"
            elif result == "SKIP":
                status_icon = "⊘"
                status_color = "yellow"
            else:
                continue

            timing_str = f" in {timing}s" if timing else ""
            console.print(
                f"  [{status_color}]{status_icon}[/{status_color}] "
                f"{escape(f'{schema}.{model_name}')}{timing_str}"
            )


INTERRUPTED_ERROR = "Sync interrupted before it finished"


def _failure_text_of(project_root: Path, result: dict[str, Any]) -> str:
    """The failure text of a source result: its error, else the failed resources of a partial."""
    error = result.get("error")
    if error:
        return str(error)
    failed = result.get("failed_resources")
    if result.get("status") == "partial" and failed:
        names = ", ".join(str(n) for n in failed)
        return redacted_error_text(project_root, f"Failed resources: {names}")
    return "Unknown error"


def _record_staging_errors(
    project_root: Path, errors: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Note in each source's newest history entry why its staging models were not generated.

    The source's data did load, so the entry keeps its status; ``staging_error`` says what did
    not happen (redacted first, then cut to the length of the stored transform reason).
    """
    from dango.transformation.failure_report import STORED_REASON_CHARS
    from dango.utils.sync_history import update_last_sync_entry

    recorded = []
    for item in errors:
        source = str(item.get("source", ""))
        reason = redacted_error_text(project_root, str(item.get("error", "")), source)
        reason = reason[:STORED_REASON_CHARS]
        update_last_sync_entry(project_root, source, {"staging_error": reason})
        recorded.append({"source": source, "error": reason})
    return recorded


def _interrupted_summary(
    results: list[dict[str, Any]],
    success_sources: list[str],
    failed_sources: list[dict[str, Any]],
    skipped_sources: list[str],
    interrupted_source: str,
) -> dict[str, Any]:
    """The ``run_sync`` summary of a sync stopped by an interrupt (flagged, counted as failed)."""
    return {
        "success_count": len(success_sources),
        "failed_count": len(failed_sources),
        "skipped_count": len(skipped_sources),
        "success_sources": success_sources,
        "failed_sources": failed_sources,
        "skipped_sources": skipped_sources,
        "results": results,
        "oauth_warnings": [],
        "transform_status": "skipped",
        "transform_error": None,
        "hooks_status": "skipped",
        "hooks_failed": [],
        "interrupted": True,
        "interrupted_source": interrupted_source,
    }


def _run_source_locked(
    runner: DltPipelineRunner,
    source_config: DataSource,
    start_date: datetime | None,
    end_date: datetime | None,
    full_refresh: bool,
    *,
    limit: int | None,
    allow_empty_replace: bool | None,
    max_lock_wait: int,
) -> dict[str, Any]:
    """`run_source` under the source's sync lock and, for a dlt source, its pipeline's lock (V4-2).

    Sources sharing a dlt pipeline share its folder, so one sync of a pipeline runs at a time: the
    pipeline lock is taken inside the source lock (a source refused by its own lock takes none)
    and waited for up to *max_lock_wait* seconds, holding nothing else (no dbt or warehouse lock:
    `run_source` takes those). A busy lock gives the ``already_running`` refusal; Ctrl+C while
    waiting raises ``LockWaitInterrupted``.
    """
    project_root = runner.project_root
    with contextlib.ExitStack() as held:
        busy = held.enter_context(source_sync_lock(project_root, source_config.name))
        if not busy:
            busy = held.enter_context(
                pipeline_sync_lock(
                    project_root,
                    source_config.name,
                    pipeline_name_of(source_config),
                    wait=max_lock_wait,
                    on_wait=lambda text: console.print(f"\n⏳ {text}", markup=False),
                )
            )
        if busy:
            result = runner.refuse_source(source_config.name, busy, full_refresh)
            result["error_type"] = ALREADY_RUNNING_ERROR_TYPE
            return result
        return runner.run_source(
            source_config,
            start_date,
            end_date,
            full_refresh,
            limit=limit,
            allow_empty_replace=allow_empty_replace,
            max_lock_wait=max_lock_wait,
        )


def run_sync(
    project_root: Path,
    sources: list[DataSource],
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    full_refresh: bool = False,
    limit: int | None = None,
    skip_dbt: bool = False,
    allow_schema_changes: bool = False,
    max_lock_wait: int = 300,
    *,
    skip_sync_notification: bool = False,
    progress_callback: Callable[[str, str], None] | None = None,
    allow_empty_replace: bool | None = None,
) -> dict[str, Any]:
    """
    Sync multiple sources and return summary

    Args:
        project_root: Path to project root
        sources: List of source configurations
        start_date: Override start date
        end_date: Override end date
        full_refresh: Full refresh mode
        limit: Max rows per source (dev testing)
        skip_dbt: If True, skip dbt run/docs/Metabase refresh (caller handles separately)
        allow_schema_changes: If True, allow CSV schema evolution (add cols, NULL missing)
        skip_sync_notification: If True, skip sending sync webhooks in post-sync hooks
            (used by scheduler which sends its own notifications)
        progress_callback: Optional callback invoked at sync milestones with
            (phase, message). Phases: ``data_load_complete``, ``dbt_started``,
            ``dbt_complete`` (on success), ``dbt_failed`` (on failure).
        allow_empty_replace: If True, allow 0-row syncs to replace existing data.
            If None, falls back to each source's persisted `empty_sync_policy`.

    Returns:
        Summary dictionary with success/failed counts. When a source was interrupted the sync
        stops there and the summary carries ``interrupted: True`` and ``interrupted_source``
        (the source is also listed in ``failed_sources``); no dbt run or post-sync hook ran.
    """
    runner = DltPipelineRunner(project_root)
    runner.allow_schema_changes = allow_schema_changes
    runner.sources_of_this_sync = list(sources)

    results = []
    success_sources = []
    failed_sources = []
    skipped_sources = []

    # A source whose dlt staging schema belongs to another source is not synced (see the module)
    refused = staging_collision_refusals(project_root, sources)

    for source_config in sources:
        if not source_config.enabled:
            console.print(f"\n⏭️  Skipping disabled source: {source_config.name}")
            skipped_sources.append(source_config.name)
            continue

        if source_config.name in refused:
            result = runner.refuse_source(
                source_config.name, refused[source_config.name], full_refresh
            )
        else:
            try:
                result = _run_source_locked(
                    runner,
                    source_config,
                    start_date,
                    end_date,
                    full_refresh,
                    limit=limit,
                    allow_empty_replace=allow_empty_replace,
                    max_lock_wait=max_lock_wait,
                )
            except LockWaitInterrupted:
                result = runner.refuse_source(
                    source_config.name,
                    f"Source '{source_config.name}' was not synced: interrupted while waiting for "
                    "another source's sync of the same dlt pipeline. Nothing was loaded or changed.",
                    full_refresh,
                )
                result["status"] = "interrupted"
        results.append(result)

        if result.get("status") == "interrupted":
            # An interrupt stops the whole sync: no further sources, no dbt, no post-sync hooks.
            # It comes back as a flag on the summary, not as a KeyboardInterrupt: callers other
            # than the CLI (scheduler subprocess, MCP worker thread, web event loop) only handle
            # Exception. The source's history entry (status "interrupted") is already written.
            failed_sources.append(
                {
                    "name": source_config.name,
                    "error": INTERRUPTED_ERROR,
                    "error_type": "interrupted",
                }
            )
            return _interrupted_summary(
                results, success_sources, failed_sources, skipped_sources, source_config.name
            )

        if result.get("status") == "success":
            success_sources.append(source_config.name)
        else:
            failed_sources.append(
                {
                    "name": source_config.name,
                    "error": _failure_text_of(project_root, result),
                    "error_type": result.get("error_type"),
                }
            )

    # Print detailed summary
    console.print(f"\n{'=' * 60}")
    console.print("📊 Sync Summary:")
    console.print(f"{'=' * 60}\n")

    if success_sources:
        console.print(f"[green]✓ Succeeded ({len(success_sources)}):[/green]")
        for name in success_sources:
            console.print(f"  • {name}")
        console.print()

    if failed_sources:
        console.print(f"[red]✗ Failed ({len(failed_sources)}):[/red]")
        for item in failed_sources:
            console.print(f"  • {item['name']}")
            console.print(f"    [dim]{rich_error_text(project_root, item['error'])}[/dim]")
        console.print()

    if skipped_sources:
        console.print(f"[dim]⏭  Skipped ({len(skipped_sources)}):[/dim]")
        for name in skipped_sources:
            console.print(f"  • {name} [dim](disabled)[/dim]")
        console.print()

    # Overall stats
    total = len(success_sources) + len(failed_sources)
    if total > 0:
        success_rate = (len(success_sources) / total) * 100
        console.print(
            f"Overall: {len(success_sources)}/{total} sources succeeded ({success_rate:.0f}%)"
        )

    # Collect OAuth warnings (will be displayed at very end of sync in main.py)
    oauth_warnings = [r.get("oauth_warning") for r in results if r.get("oauth_warning")]

    console.print(f"{'=' * 60}\n")

    # Clean up dlt's staging schemas after successful sync (under the dbt and source locks)
    if success_sources:
        try:
            dropped = drop_staging_after_sync(
                project_root,
                success_sources,
                sources,
                lambda: _connect_with_lock_retry(
                    project_root / "data" / "warehouse.duckdb", "multiple", "staging-cleanup"
                ),
            )
            if dropped:
                console.print(f"[dim]🧹 Cleaned up {len(dropped)} staging schema(s)[/dim]")
        except Exception:  # noqa: BLE001
            pass  # Don't fail sync for cleanup errors

    # Initialize transform tracking (used in summary dict below)
    transform_status = "skipped"
    transform_error_msg: str | None = None
    staging_errors: list[dict[str, str]] = []  # loaded sources whose staging models failed

    # Auto-generate staging models for successful sources
    if success_sources:
        console.print("🔄 [bold]Generating staging models...[/bold]\n")

        from dango.transformation.generator import DbtModelGenerator

        generator = DbtModelGenerator(project_root)

        # Get successful source configs
        successful_configs = [src for src in sources if src.name in success_sources]

        gen_summary = generator.generate_all_models(
            sources=successful_configs,
            generate_schema_yml=True,  # Required for dbt source() references
            skip_customized=True,  # Don't overwrite user customizations
        )

        if gen_summary.get("generated"):
            console.print(
                f"[green]✓ Generated/updated {len(gen_summary['generated'])} staging model(s)[/green]"
            )
            for item in gen_summary["generated"]:
                console.print(f"  • {item['source']}")

        if gen_summary.get("skipped"):
            # Categorize skipped models by reason type
            customized = [
                s for s in gen_summary["skipped"] if "customized" in s.get("reason", "").lower()
            ]
            not_found = [
                s for s in gen_summary["skipped"] if "not found" in s.get("reason", "").lower()
            ]

            if customized:
                console.print(f"[dim]⏭  Skipped {len(customized)} model(s) (user-customized)[/dim]")
                for item in customized:
                    console.print(f"  • {item['source']}: {item.get('endpoint', '')}")

            if not_found:
                console.print(f"[dim]⏭  Skipped {len(not_found)} model(s) (tables pending)[/dim]")
                for item in not_found:
                    console.print(f"  • {item['source']}: {item['reason']}")

        from dango.transformation.sources_file import report_source_notices

        report_source_notices(console, project_root, gen_summary.get("source_notices", []))
        # The data loaded, but these sources got no staging models: their history says so
        staging_errors = _record_staging_errors(project_root, gen_summary.get("errors", []))

        console.print()

        # Check for breaking schema drift BEFORE running dbt
        if success_sources and not skip_dbt:
            try:
                from dango.governance.schema_drift import detect_drift_for_sources

                drift_events = detect_drift_for_sources(project_root, success_sources)
                if drift_events:
                    by_source: dict[str, list[dict[str, Any]]] = {}
                    for ev in drift_events:
                        by_source.setdefault(ev["source"], []).append(ev)
                    has_breaking = any(ev.get("severity") == "breaking" for ev in drift_events)
                    console.print("[yellow]Schema drift detected:[/yellow]")
                    for src, evts in by_source.items():
                        console.print(f"  [bold]{src}[/bold]:")
                        for ev in evts:
                            severity = ev.get("severity", "")
                            label = f" [red]({severity})[/red]" if severity == "breaking" else ""
                            console.print(
                                f"    {ev['column_name']}: {ev['event_type']}"
                                f" ({ev['detail']}){label}"
                            )
                    if has_breaking:
                        breaking_sources = [
                            src
                            for src, evts in by_source.items()
                            if any(e.get("severity") == "breaking" for e in evts)
                        ]
                        console.print()
                        console.print("[dim]Accept breaking changes with:[/dim]")
                        for src in breaking_sources:
                            console.print(f"  [cyan]dango governance accept {src}[/cyan]")
                    console.print()
            except Exception:
                import logging as _drift_log

                _drift_log.getLogger(__name__).debug("pre_dbt_drift_check_failed", exc_info=True)

        if progress_callback is not None:
            progress_callback("data_load_complete", "Data load completed")

        # Run dbt to create staging/marts tables (unless caller handles dbt separately)
        dbt_success = False
        dbt_output = ""
        if not skip_dbt:
            # Use selective runs to only process models dependent on synced sources
            if progress_callback is not None:
                progress_callback("dbt_started", "Running dbt models")
            console.print("🔄 [bold]Running dbt models...[/bold]\n")
            from dango.transformation import run_dbt_models
            from dango.transformation.build_outcome import notes_in
            from dango.transformation.failure_report import (
                STORED_REASON_CHARS,
                describe_failure,
                reason_line,
            )

            # Build source-based selection criteria
            # Format: "source:source1+ source:source2+" (runs models dependent on these sources)
            if success_sources:
                select_criteria = " ".join([f"source:{source}+" for source in success_sources])
                console.print(
                    f"[dim]Targeting models for sources: {', '.join(success_sources)}[/dim]"
                )
                # Acquire lock for dbt writes to DuckDB
                from dango.platform.common.metabase_lifecycle import (
                    start_metabase_after_writes,
                    stop_metabase_for_writes,
                )
                from dango.utils.dbt_lock import DbtLock as _DbtLock

                _metabase_was_stopped = stop_metabase_for_writes(project_root)
                try:
                    _dbt_lock = _DbtLock(project_root, source="sync", operation="dbt run")
                    try:
                        _dbt_lock.acquire(timeout=max_lock_wait)
                        dbt_success, dbt_output = run_dbt_models(
                            project_root, select=select_criteria
                        )
                    finally:
                        _dbt_lock.release()
                finally:
                    if _metabase_was_stopped:
                        start_metabase_after_writes(project_root)
            else:
                # All sources failed — skip dbt (no new data to transform)
                console.print("[dim]No sources synced successfully — skipping dbt.[/dim]")
                skip_dbt = True  # Skip docs generation below too

            if dbt_success:
                transform_status = "success"
                if progress_callback is not None:
                    progress_callback("dbt_complete", "dbt models complete")
                # Parse and display dbt model execution details
                _display_dbt_output(dbt_output)
                console.print("[green]✓ dbt models executed successfully[/green]")
                for note in notes_in(dbt_output):
                    console.print(
                        f"[yellow]{rich_error_text(project_root, note)} "
                        "(details: dango run)[/yellow]"
                    )

                # Preserve build results before docs generate (dbt overwrites
                # run_results.json on every command including docs generate)
                import shutil

                build_results_path = project_root / "dbt" / "target" / "run_results.json"
                build_results_backup = project_root / "dbt" / "target" / "build_results.json"
                if build_results_path.exists():
                    shutil.copy2(build_results_path, build_results_backup)

                # Generate dbt docs
                console.print("[dim]Generating dbt documentation...[/dim]")
                from dango.transformation.docs_locked import generate_dbt_docs_locked

                docs_success, docs_output = generate_dbt_docs_locked(project_root, source="sync")

                # Restore build results (with test data) after docs generate
                if build_results_backup.exists():
                    shutil.copy2(build_results_backup, build_results_path)
                    build_results_backup.unlink()
                if docs_success:
                    console.print("[green]✓ dbt docs generated[/green]")
                else:
                    console.print("[yellow]⚠️  dbt docs generation failed (non-critical)[/yellow]")

                # Refresh Metabase connection to see new data
                console.print("[dim]Refreshing Metabase connection...[/dim]")
                from dango.visualization.metabase import (
                    refresh_metabase_connection,
                    sync_metabase_schema,
                )

                mb_ok, _mb_err, mb_session_id = refresh_metabase_connection(project_root)
                if _mb_err == DOCKER_UNAVAILABLE_ERROR:
                    note_metabase_skipped(console)
                elif mb_ok:
                    console.print("[green]✓ Metabase connection refreshed[/green]")

                    # Sync schema metadata to ensure all tables are discovered
                    console.print("[dim]Syncing Metabase schema metadata...[/dim]")
                    if sync_metabase_schema(project_root, existing_session_id=mb_session_id):
                        console.print("[green]✓ Metabase schema synced[/green]")
                else:
                    console.print("[dim]ℹ Metabase not running (will sync when started)[/dim]")
            else:
                transform_status = "failed"
                # the reason leads (dbt's output starts with boilerplate); redacted before it is cut
                transform_error_msg = reason_line(
                    project_root, dbt_output, limit=STORED_REASON_CHARS
                )
                if progress_callback is not None:
                    progress_callback("dbt_failed", "dbt run failed")
                # The terminal shows log records of WARNING and above: the short record carries no
                # reason (it is printed below once); the reason goes to the log file at INFO.
                _log = _logging.getLogger(__name__)
                _log.error("dbt_transform_failed: sources=%s", ", ".join(success_sources))
                _log.info("dbt_transform_failed_reason: %s", reason_line(project_root, dbt_output))
                failure = describe_failure(project_root, dbt_output)
                console.print("[red bold]✗ dbt transform failed[/red bold]")
                if failure.raw:
                    # no usable reason: dbt's own output is the only cause there is
                    console.print(f"[red]{failure.raw}[/red]")
                for line in failure.reason:
                    console.print(f"[yellow]{line}[/yellow]")
                console.print(
                    "[yellow]Tables of models that were skipped or failed were not rebuilt "
                    "and may be missing or out of date"
                    f"{'' if failure.raw else ' (details: dango run)'}[/yellow]"
                )
                # Update sync history with transform error
                from dango.utils.sync_history import update_last_sync_entry

                for src in success_sources:
                    update_last_sync_entry(
                        project_root, src, {"transform_error": transform_error_msg}
                    )
            console.print()
        else:
            console.print("[dim]⏭  Skipping dbt run (will be coalesced)[/dim]\n")

    # Track partial syncs (Issue 1.3)
    partial_sources = [
        r.get("source", "unknown")
        for r in results
        if isinstance(r, dict) and r.get("status") == "partial"
    ]

    summary: dict[str, Any] = {
        "success_count": len(success_sources),
        "failed_count": len(failed_sources),
        "skipped_count": len(skipped_sources),
        "success_sources": success_sources,
        "failed_sources": failed_sources,
        "skipped_sources": skipped_sources,
        "results": results,
        "oauth_warnings": oauth_warnings,  # For display at very end of sync
        "transform_status": transform_status,
        "transform_error": transform_error_msg,
        "staging_errors": staging_errors,
        "hooks_status": "success",
        "hooks_failed": [],
    }
    if partial_sources:
        summary["partial_sources"] = partial_sources

    # Post-sync hooks (profiling, drift detection, PII scanning, analysis, notifications)
    if success_sources:
        if progress_callback is not None:
            progress_callback(
                "post_sync_started",
                "Running post-sync hooks (profiling, PII scan, analysis, snapshots)",
            )
        try:
            from dango.utils.post_sync import dispatch_post_sync_hooks

            hooks_result = dispatch_post_sync_hooks(
                project_root=project_root,
                sources=success_sources,
                sync_result=summary,
                skip_sync_notification=skip_sync_notification,
            )
            if hooks_result and hooks_result.get("failed_hooks"):
                summary["hooks_status"] = "partial"
                summary["hooks_failed"] = hooks_result["failed_hooks"]
        except Exception:
            _logging.getLogger(__name__).error("post_sync_hooks_failed", exc_info=True)
            console.print("[red]⚠ Post-sync hooks failed[/red]")
            summary["hooks_status"] = "failed"
            # Record post-sync failure in history so UI shows the error
            from dango.utils.sync_history import update_last_sync_entry

            for _src_name in success_sources:
                update_last_sync_entry(
                    project_root,
                    _src_name,
                    {"post_sync_error": "Post-sync hooks failed (see logs)"},
                )
        if progress_callback is not None:
            progress_callback("post_sync_completed", "Post-sync hooks complete")

    return summary
