# transformation/

## Purpose

Integrates with dbt for data transformation, including auto-generation of staging models from ingested data sources with deduplication strategy mapping.

## Files

| File | Purpose | Key Functions/Classes |
|------|---------|----------------------|
| `__init__.py` | dbt CLI execution functions (`run_dbt_models` first calls `check_scaffold(project_root, "run")` and returns its missing-file text, so scheduler, upload and MCP callers never reach dbt without `dbt/`) | `run_dbt_models`, `run_dbt_snapshots`, `generate_dbt_docs`, `installed_dbt_version`, `_get_dbt_executable`, `_dbt_telemetry_env` |
| `generator.py` | Auto-generates dbt staging models from data sources. Quotes DuckDB keywords/digit-leading column names; data-derived text goes through `dango/utils/dbt_escaping.py` filters so dbt never renders it as Jinja. Every file is written with `utils/atomic_files.write_text_atomic`; an empty staging model, `sources_<source>.yml` or `stg_<source>.yml` (left by an interrupted write in an earlier version) is generated again, not treated as the user's | `DbtModelGenerator`, `generate_staging_models`, `_quote_column_name` |
| `sources_file.py` | Tables that appear after `sources_<source>.yml` was written: appended only while the file still matches its recorded hash (existing bytes kept, atomic replace); otherwise the user is told which tables to add and the generator writes no new model for them. `SchemaFiles` reads `sources:` from every dbt resource path (each file parsed once per generator run, with libyaml when available), so a table declared elsewhere is never declared twice | `list_new_tables`, `SchemaFiles`, `load_yaml`, `report_source_notices`, `apply_registry_descriptions` |
| `model_service.py` | Non-interactive create/update/remove of dbt models (naming, lineage validation, SQL rendering, `dbt parse` gate (no config lock held while it runs) with a per-model rollback (the SQL file is written, and on failure checked and written back, under the config lock, so a parallel call's saved SQL is never replaced; a docs-only change never writes the SQL file back), `DbtLock`-guarded table drop); used by the model wizard, `dango model remove`, and MCP model tools | `create_model`, `update_model`, `remove_model`, `validate_model_sql`, `render_model_sql`, `extract_refs`, `find_model`, `list_models`, `parse_project`, `ModelServiceError` |
| `model_snapshot.py` | The undo record of a model change: `FileSnapshot.write()` notes a file's prior bytes and the bytes it writes (noted before the write, never read back, so a failure after the file is replaced is still undone) and writes it, `restore()` puts back only files this call wrote and leaves one another call changed; both under the config lock | `FileSnapshot` |
| `model_common.py` | Shared types (`ModelServiceError`, `ModelChangeResult`), naming normalisation and recursive model lookup | `normalize_model_name`, `find_model`, `list_models` |
| `model_sql.py` | `ref()`/`source()` extraction, lineage validation, SQL file rendering | `extract_refs`, `validate_model_sql`, `render_model_sql` |
| `model_sql_guard.py` | Fail-closed check of service/agent-written model SQL (Jinja allow-list, `config()` key allow-list, one SELECT, row-source allow-list, function allow-list); called from `validate_model_sql` | `check_model_sql`, `FILE_EXTENSIONS` |
| `model_sql_functions.py` | Function allow-list for the guard: `duckdb_function_allowlist.txt` (built-in DuckDB functions, regenerate with `scripts/generate_duckdb_function_allowlist.py` after a DuckDB upgrade) minus the deny set, plus parser-level syntax names | `function_error`, `is_denied_function`, `load_function_allowlist` |
| `model_docs_guard.py` | Fail-closed check of service/agent-written docs (no Jinja; built-in tests with SQL-free arguments only); called from `validate_column_entries` | `check_docs_input` |
| `model_docs.py` | schema.yml helpers that preserve every other key (tests, config, other models, top-level keys); `upsert_model_docs`/`remove_model_docs` and `update_source_table_docs` read, change and write under `config_transaction` (parallel MCP calls share one schema.yml); `DocsMemo(project_root, layer, model)` remembers one model's entry so a failed `update_model`/`create_model`/`remove_model` undoes only its own change (never a whole-file copy: the rollback runs after `dbt parse`, which is outside the lock): the original bytes come back when nobody else wrote the file (comments kept), otherwise only this model's entry is put back, and an entry another call changed meanwhile is left as it is | `locate_model_docs`, `DocsMemo`, `upsert_model_docs`, `remove_model_docs`, `resolve_docs_path` |
| `build_outcome.py` | Decides from this build's `run_results.json` whether a non-zero `dbt build` still transformed the data (only failed data tests with nothing skipped or errored); fails closed when results are missing, stale or unreadable; words the skipped/errored models and failed tests as `dango: ...` lines in the `run_dbt_models` output. Never raises | `assess_failed_build`, `BuildVerdict`, `failure_notes`, `tests_only_note`, `stop_signal`, `stopped_note`, `notes_in`, `without_notes`, `UNEXPLAINED_NOTE`, `ERRORED_NOTE_START` |
| `failure_report.py` | Turns a failed `run_dbt_models` output into what `dango sync` prints once (the `dango:` notes plus dbt's own error message for failed nodes; dbt's raw output only when no reason is known) and the one-line redacted reason that is stored and sent (`reason_line`: sync history, scheduler records, activity log, `dango.log`, webhooks, WebSocket). `reason_line` never carries DuckDB's message, which can quote a cell value: it names each failed node and its error kind (`model x (Conversion Error)`); a node header counts only on a line dbt stamped with its time, so a value that holds `Failure in model x` on a line of its own adds no node; and only a kind on the fixed list of DuckDB exception names (`_DUCKDB_KINDS`) is kept, so no word of the error text can get in (any other kind-shaped line becomes `Error`); an unexplained failure (dbt stopped before its summary) keeps its first error line: a project-level error (parse, profile, packages, connection) keeps its message with a DuckDB message cut to its kind; a node that failed while running against data (`Runtime Error in model x`, `Database Error in model x`) and a failing hook (`Compilation Error in operation <hook>`: dbt compiles `on-run-start`/`on-run-end` during the run, so a hook macro can read data) and a bare error line keep only dbt's header and a listed DuckDB kind, or a fixed sentence pointing to dbt's log (a Python model's error can quote a value). An `IO Error` line is kept whole: it names a file, not data. Redacts before cutting or escaping. Never raises | `describe_failure`, `FailureText`, `reason_line`, `exception_line` |
| `build_finalize.py` | Shared post-`dbt build` steps and run_results summary; used by `dango run` and MCP `run_transform`. Node messages are redacted before they are cut. Model status always; schema.yml sync (nested models) + Metabase refresh only on success. A status or schema.yml file that could not be saved (full disk) is reported as `model_status`/`schema_sync` `"error"`, with `schema_sync_unsaved` naming the models. Never raises | `finalize_dbt_build`, `summarize_run_results` |
| `dbt_profile.py` | The local `dbt/profiles.yml`: `render_profiles_yml` is the one text `dango init` writes (DuckDB path `../data/warehouse.duckdb` relative to `dbt/`, no extensions, the profile key quoted so a project named `on`/`no`/`true`/`null` still works; `dango init` quotes the same keys in `dbt_project.yml`); `ensure_profiles_yml` recreates a missing one (a git clone has none: Dango's .gitignore lists it) from the `profile:` in `dbt/dbt_project.yml`, written to a temporary file and hard-linked into place (renamed where hard links are unsupported), so a kill leaves no half-written file and an existing file or link is never replaced. `ensure_profiles_quietly` (never raises) runs before every dbt launch: `run_dbt_models`, `run_dbt_snapshots`, `generate_dbt_docs`, `parse_project`, the web model run, the file watcher and `dango docs` | `render_profiles_yml`, `ensure_profiles_yml`, `ensure_profiles_quietly`, `profile_name_from_project`, `ProfileNotRecreatable` |
| `docs_locked.py` | `dbt docs generate` under `DbtLock` for callers that run it outside any other lock holder (scheduler coalesced run, sync, initial sync, file watcher, `source remove`). Never raises: a busy warehouse logs one warning and returns `(False, message)`. Callers already inside a lock (MCP `generate_docs`) call `generate_dbt_docs` directly | `generate_dbt_docs_locked`, `DOCS_LOCK_WAIT_SECONDS` |

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Change dbt run behavior | `__init__.py` (`run_dbt_models`) | Manual: `dango run` |
| Change dbt telemetry opt-out env injection | `__init__.py` (`_dbt_telemetry_env`) | `pytest tests/unit/test_telemetry_unified.py` |
| Add a new dedup strategy mapping | `generator.py` (`CSV_TO_DBT_STRATEGY_MAP`) | Manual: `dango generate` with source using new strategy |
| Change generated model SQL | `generator.py` + `dango/templates/dbt/staging_model.sql.j2` | Manual: `dango generate` and inspect output |
| Change sources.yml generation | `generator.py` (`generate_sources_yml`) | Manual: `dango generate` and inspect `dbt/models/staging/` |

## Dependencies

**Imports from:**
- `dango/config/models.py` — `DataSource`, `SourceType`, `DeduplicationStrategy`
- `dango/utils/dbt_status.py` — `update_model_status` (lazy import in `run_dbt_models` and `build_finalize.py`)
- `failure_report.py` imports `build_outcome` and `dango/utils/error_text.py`; its callers are `dlt_runner.run_sync` (printed failure, stored reason), `platform/scheduling/jobs` (coalesced and scheduled dbt) and `web/routes/upload.run_dbt_after_delete` (stored reason)
- A dbt process stopped by a signal (negative exit code, or 137) is reported by `run_dbt_models`, `run_dbt_snapshots` and `dango run` as stopped by the system (`stop_signal`, `stopped_note`), not as a model error
- The generator names a `rest_api` mapping endpoint by its `name` (else its path); a generation failure becomes a `source_notices` entry with an `error` key, printed by `report_source_notices` (`dango generate` prints errors itself and filters those out)
- `build_outcome.py` imports `build_finalize.summarize_run_results`; `run_dbt_models` imports `build_outcome` lazily
- `dango/cli/schema_manager.py`, `dango/visualization/metabase.py` — lazy imports in `build_finalize.py`

**Used by:**
- `dango/ingestion/dlt_runner.py` (`run_sync`) and `dango/cli/commands/transform.py` (`dango generate`) — `report_source_notices` for the generator's `source_notices`
- `dango/cli/commands/transform.py` (`dango run`) and `dango/cli/commands/mcp_operations.py` (`run_transform`) — `finalize_dbt_build`, `summarize_run_results`
- `dango/cli/main.py` — `DbtModelGenerator` for `dango generate` command
- `dango/cli/commands/snapshot.py` — `run_dbt_snapshots` for `dango snapshot run`
- `dango/ingestion/dlt_runner.py` — `DbtModelGenerator`, `run_dbt_models`, `generate_dbt_docs` for post-sync auto-transform
- `dango/web/app.py` — `run_dbt_models` via API endpoint
- `dango/platform/watcher_runner.py` — `generate_dbt_docs` for watch-triggered doc generation
- `_dbt_telemetry_env()` also makes dbt write UTF-8 (`utils/stdio.utf8_stdio_env()`), so a new dbt launch must pass it (`tests/unit/test_child_stdio_rule.py`)
- `_dbt_telemetry_env()` specifically is also imported directly by every other dbt-invoking `subprocess.run` call site outside this module, so the dbt telemetry opt-out (`dango telemetry off --provider dbt`) covers all of them, not just the three functions above: `dango/cli/commands/transform.py` (`dango run`, `dango docs`), `dango/platform/local/watcher_runner.py` (`run_dbt_command`, file-watcher-triggered), `dango/web/routes/dbt.py` (`run_dbt_model_task`, web UI model run), `dango/cli/commands/dev.py` (`_run_dev_dbt`), `dango/cli/init.py` (`_generate_dbt_docs`), `dango/transformation/model_service.py` (`parse_project`, also used by `dango/cli/model_wizard.py`), `dango/cli/validate.py` (`_validate_dbt_models`)

## Testing

- **Unit:** None yet (will be `tests/unit/test_transformation.py`)
- **Integration:** None yet (will be `tests/integration/test_transformation.py`)
- **Manual:** `dango generate` then `dango run` in a dango project directory

## Don't Modify

| File | Reason |
|------|--------|
| `generator.py` dedup strategy mappings (`CSV_TO_DBT_STRATEGY_MAP`, `DBT_TEMPLATE_STRATEGIES`) | Maps config dedup strategies to dbt SQL patterns; changes must be coordinated with `config/models.py` `DeduplicationStrategy` enum |
| Jinja2 templates in `dango/templates/dbt/` | Templates define generated model SQL syntax; changes cascade to all auto-generated models |
