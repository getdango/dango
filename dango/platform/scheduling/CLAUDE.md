# scheduling/

## Purpose

APScheduler-based job scheduling for Dango data pipelines. Manages scheduled syncs and dbt runs with retry, timeout, cancellation, and execution history tracking. Used by both `dango start` (local) and `dango serve` (cloud).

## Files

| File | Purpose | Key Functions/Classes |
|------|---------|----------------------|
| `__init__.py` (64 lines) | Re-exports public API | `SchedulerService`, `ResilienceConfig`, `run_with_resilience`, history functions, job functions |
| `scheduler.py` (514 lines) | APScheduler wrapper with SQLite persistence, event listeners, cancellation | `SchedulerService` |
| `resilience.py` (245 lines) | Retry with backoff, timeout via thread kill (dbt and script jobs; a sync job passes `inject_timeout=False` and enforces its own deadline), cancellation flags | `ResilienceConfig`, `run_with_resilience`, `_execute_with_timeout`, `_raise_in_thread` |
| `history_close.py` | `record_failure_if_running()`: marks an execution row failed only while it is still `running` (used when the process that owned the row died) | `record_failure_if_running` |
| `history.py` (499 lines) | Execution history tracking in scheduler SQLite DB | `record_start`, `record_completion`, `record_failure`, `record_cancellation`, `record_timeout`, `get_schedule_history`, `get_recent_history`, `get_average_duration`, `get_last_run`, `cleanup_old_records` |
| `jobs.py` (1627 lines) | Module-level job functions (pickle-safe for APScheduler). Supports `skip_dbt` for SYNC_ONLY schedules and `run_scheduled_script` for SCRIPT schedules. Writes to activity log on start/complete/fail/timeout/cancel. A source refused because a sync of it is already running (`ingestion/source_lock.py`) is recorded as failed but its models are not marked stale. | `configure_jobs`, `run_scheduled_sync`, `run_scheduled_dbt`, `run_scheduled_script` |
| `sync_trigger.py` (330 lines) | Subprocess entrypoint for sync operations — progress writing (incl. dbt phase passthrough via progress_callback), lock acquisition, OAuth validation. As `__main__` it calls `redact_standard_streams()` before `configure_logging()`, so the sync log (its stdout/stderr) is masked as written; the final JSON result line goes to `sys.__stdout__` unchanged (its `error` is already redacted) `run_manual_sync(record_execution=...)`: with `record_execution=False` (scheduled syncs) it opens and closes no execution row | `run_manual_sync()`, `_write_status()` |

## Key Conventions

- **Scheduled script containment:** `run_scheduled_script` and `config/schedules.py` accept a script only when its resolved path `is_relative_to()` the resolved `scripts/` directory (a path-component test, never a string prefix).
- **Only the starter enforces a sync's deadline:** a scheduled sync's limit is the schedule's `timeout_minutes` (default 60, any value). `_run_scheduled_sync_impl` polls each source with the time left, starts no source after the deadline, and at the deadline stops the sync process and everything it started (`sync_deadline.finish_timed_out()`), then raises `JobTimeoutError`, recorded as `timeout`. The sync process has no alarm of its own, and is launched with `record_execution=False` so it writes no execution row of its own (the job's row is the only one).
- **A scheduled sync subprocess never outlives its job:** `_run_scheduled_sync_impl` calls `sync_stop.stop_sync_process()` in a `finally` for every source sync that did not complete (timeout, cancel, error, failure), before the job records its outcome. `sync_trigger`'s `__main__` turns SIGTERM into `KeyboardInterrupt` so the stopped sync releases the warehouse lock and records itself; it can still be killed (grace expired, or any stop on Windows), so a kill between two dlt commits can duplicate append rows.
- **Resilience callback kwargs contract:** Retry callbacks receive `job_id, attempt, max_retries, next_retry_delay, error`. Timeout callbacks receive `job_id, timeout_minutes`. Cancel callbacks receive `job_id`. All callers (TASK-039/041) must match these signatures.
- **CPython-specific timeout kill:** `_raise_in_thread()` uses `PyThreadState_SetAsyncExc` — only works for Python bytecode. Threads blocked in C extensions (DuckDB queries, network I/O) defer the exception until returning to bytecode. Use DuckDB query timeouts and DbtLock timeouts as additional backstops.
- **`_on_job_missed` only logs:** Missed runs do not create execution history records. This is a known v1 limitation — missed jobs are invisible in the history UI and excluded from average duration calculations.
- **Exception handler side-effect completeness:** When adding exception handlers that mirror existing ones (e.g., `JobTimeoutError` alongside `JobCancelledError`), copy ALL side-effect calls: broadcast + notify + log + record. Omitting any one creates silent inconsistencies.

For additional scheduling patterns, see [`platform/CLAUDE.md`](../CLAUDE.md) § Scheduling patterns:
- APScheduler dual-patch testing (mock both `SQLAlchemyJobStore` and `AsyncIOScheduler`)
- No atomic trigger update (remove + re-add)
- Cron interval estimation needs sampling (5+ intervals, return minimum)
- `dbt_lock` module/function collision workaround
- Job function signature coupling with `config/schedules.py`
- APScheduler is untyped (budget review time)

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Add a new scheduled job type | `jobs.py`, `config/schedules.py` | `pytest tests/unit/test_scheduler.py tests/unit/test_sync_jobs.py` |
| Change retry/timeout defaults | `resilience.py` (`ResilienceConfig`) | `pytest tests/unit/test_scheduler_resilience.py` |
| Query execution history | `history.py` | `pytest tests/unit/test_execution_history.py` |
| Add a new history status | `history.py` (add constant + recording function) | `pytest tests/unit/test_execution_history.py` |
| Modify scheduler lifecycle | `scheduler.py` (`SchedulerService`) | `pytest tests/unit/test_scheduler.py` |
| Trigger manual sync from SSH | `sync_trigger.py` | `pytest tests/unit/test_sync_trigger.py` |

## Dependencies

**Imports from:**
- `apscheduler` — `AsyncIOScheduler`, `SQLAlchemyJobStore`, `ThreadPoolExecutor`, event types
- `sqlalchemy` — required by APScheduler job store
- `dango.config` — `ConfigLoader`, schedule config models, `reload_schedules`
- `dango.ingestion` — `run_sync` (via lazy import in `jobs.py`)
- `dango.transformation` — `run_dbt_models` (via lazy import in `jobs.py`)
- `dango.utils` — `DbtLock`, `activity_log`, `sync_history`
- `dango.exceptions` — `JobCancelledError`, `JobTimeoutError`
- `dango.logging` — `get_logger`

**Used by:**
- `dango.web.app` — `SchedulerService` lifecycle (startup/shutdown)
- `dango.web.routes.schedules` — schedule CRUD, trigger, cancel, history
- `dango.web.routes.health` — scheduler status in platform health
- `dango.cli.commands.schedule` — CLI schedule management

## Testing

- **Unit:** `pytest tests/unit/test_scheduler.py tests/unit/test_scheduler_resilience.py tests/unit/test_execution_history.py tests/unit/test_sync_jobs.py tests/unit/test_sync_trigger.py`
- **Manual:** `dango start` (starts scheduler), web UI `/schedules` page

## Don't Modify

| File | Reason |
|------|--------|
| `history.py` table schema | Existing scheduler.db files depend on this schema; migrations required for changes |
| `jobs.py` function names | APScheduler job store references functions by module path; renames break persisted jobs |
| `__init__.py` export list | `web/`, `cli/`, and `config/` depend on re-exported symbols |
