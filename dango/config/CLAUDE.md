# config/

## Purpose

Loads, validates, and manages dango project configuration files (project.yml, sources.yml) and dlt credentials.

## Files

| File | Purpose | Key Functions/Classes |
|------|---------|----------------------|
| `__init__.py` | Public exports, `__all__` | Re-exports all public symbols |
| `date_formats.py` | Which strptime layouts the file-source settings `date_format` and `timestamp_format` accept (codes `%d %m %b %B %Y %y`, plus `%H %I %M %S %p` for timestamps; a day, month and year once each) and the plain-words reason for a refusal. Pure functions | `format_problem`, `validated_format`, `EXAMPLES` |
| `models.py` | Pydantic models for config data | `DangoConfig`, `ProjectContext`, `SourcesConfig`, `DataSource`, `SourceType`, `DeduplicationStrategy`, `PlatformSettings`, `Stakeholder`, `CSVSourceConfig` (incl. optional `date_format`, `timestamp_format`, validated on load), `LocalFilesSourceConfig`, `GoogleSheetsSourceConfig`, `StripeSourceConfig`, `CloudConfig` (incl. `provider`, `firewall_id`, `deploy_branch`, `backup`), `BackupConfig`, `SpacesRetentionConfig` |
| `loader.py` | Load/save YAML config files | `ConfigLoader` (`load_platform_settings()` reads only the `platform:` section of project.yml; an invalid value raises `ConfigValidationError`; `save_yaml()` writes through a uniquely named temp file and `os.replace` under `config_lock()` (`.dango/state/config.lock`); wrap a read-modify-write of a config file in `with loader.config_lock():` so another process's change is not saved over: `set_source_enabled`, `append_source` and the `dango source add` wizard do) |
| `source_paths.py` | Spelling of a file source's `directory` in sources.yml: relative paths are written with `/` (`CSVSourceConfig` serializer); a Windows-written backslashed value is read as folders unless something with that exact name exists (applied by `ConfigLoader.load_sources_config()` and by the web file routes, which read the YAML directly). Also `local_separators_to_posix()`: script names (`ScriptConfig.path`, `ScheduleConfig.script_path`) use `/` on Windows | `portable_directory()`, `read_directory()`, `local_separators_to_posix()` |
| `transaction.py` | The one way to change a shared config file: `config_transaction(project_root)` (the config lock) and `write_config_text()` (inside it, via `utils/atomic_files.py`: follows a symlink, keeps the file mode, refuses a read-only file unless `allow_read_only`, which only `save_yaml` passes; credential files via `write_private_text`; outside a folder that has `.dango` the lock is skipped and no lock file is created); `tests/unit/test_config_writes_guard.py` fails on a config write outside it | `config_transaction()`, `write_config_text()` |
| `source_checks.py` | Read-only checks over sources.yml and generated staging files: duplicate names, unknown keys in a source block, orphaned staging files + delete command, plain-words schema errors for `dango source edit`, and the pairs of sources whose schemas collide with another's staging schemas (for `dango validate`) | `duplicate_source_names`, `duplicate_names_message`, `load_raw_source_entries`, `unknown_source_keys`, `find_orphaned_staging_files`, `delete_command`, `describe_sources_errors`, `staging_collisions`, `refresh_staging_collisions` |
| `source_datasets.py` | Which schemas and tables a configured source writes to, from the values the runner uses: `raw_<name>`, a `dlt_native` `dataset_name`, and the name dlt rewrites it to (snake case). Used by `dango db clean`, the MCP orphan report and `dango source remove`. Pure functions, runs on Windows, macOS and Linux | `dataset_name_of`, `pipeline_name_of`, `schemas_of`, `refresh_staging_schemas`, `tables_of` |
| `comment_backup.py` | Copy a file to `.dango/backups/comments/` before a rewrite drops the user's comments (not the ones Dango's templates write) or settings the caller names (`dropped_keys`); refuses the write if the copy cannot be saved. Runs on Windows, macOS and Linux | `keep_comment_copy`, `CommentCopyError` |
| `dropped_keys.py` | Which settings of `project.yml`/`sources.yml` a model-based save drops because Dango's models do not know them (a key the models know and the save removes, such as a removed source, is not listed). `ConfigLoader.save_config`, `save_sources_config` and `save_project_context` pass them to `keep_comment_copy`, so the file is copied first and the keys are named (A14). `known_project_data` / `known_sources_data` give the file as the models read it; a field's validation alias (Slack's `token_env`, `channels`) counts as known only when the file's value under it is the one the field keeps. Pure functions | `dropped_unknown_keys`, `key_paths`, `unknown_keys_dropped_from`, `known_project_data`, `known_sources_data` |
| `helpers.py` | Config convenience functions | `find_project_root`, `get_config`, `load_config`, `save_config`, `check_unreferenced_custom_sources`, `format_unreferenced_sources_warning` |
| `auth_loading.py` | Fail-safe `auth:` loader for the web server (WARNING + cloud 30d/60min fallback) | `load_auth_config_safe` |
| `schedules.py` | Schedule config models, validation, reload. `ScheduleType` enum: SYNC, SYNC_ONLY, DBT, SCRIPT. `reload_schedules` replaces a stored job when its trigger or any kwarg changed, `_timeout_minutes` included (the job runs with the timeout stored in its own kwargs), keeping `next_run_time` when only kwargs changed | `ScheduleConfig`, `SchedulesConfig`, `ScheduleType`, `ReloadResult`, `CRON_PRESETS`, `load_schedules_config`, `save_schedules_config` (preserves non-`schedules` sections such as `notifications.webhooks`, atomic), `validate_schedules`, `reload_schedules`, `log_startup_checks` |
| `scripts.py` | Per-script timeout override, declared `env:` names and `warehouse: read|write` for the Scripts page (`.dango/scripts.yml`), mirroring `schedules.py`'s `timeout_minutes` pattern (1.0.8-BUGS-FOUND) | `ScriptConfig`, `ScriptsConfig`, `load_scripts_config`, `DEFAULT_SCRIPT_TIMEOUT_SECONDS` |
| `credentials.py` | Credential loading for dlt sources. The `ConfigError` for invalid TOML carries only the line and column (never the parser's message or a chained cause, which quote the file) | `CredentialManager`, `init_dlt_directory` |
| `cloud_credentials.py` | Cloud provider credential persistence (`~/.dango/credentials`, INI, 0o600) | `get_do_token`, `save_do_token`, `clear_do_token` |
| `exceptions.py` | Re-export shim — classes live in `dango/exceptions.py` | `ConfigError`, `ConfigNotFoundError`, `ConfigValidationError`, `ProjectNotFoundError` |

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Add a new config field | `models.py` | `pytest tests/unit/test_config_models.py` |
| Add a new source type | `models.py` (`SourceType` enum) | `pytest tests/unit/test_config_models.py` |
| Change config loading logic | `loader.py` | `pytest tests/unit/test_config_loader.py` |
| Add a new config error type | `exceptions.py` | `pytest tests/unit/test_config_loader.py` |
| Add/modify schedule config | `schedules.py` | `pytest tests/unit/test_schedules_config.py tests/unit/test_schedules_loading.py` |
| Add/modify per-script timeout config | `scripts.py` | `pytest tests/unit/test_config_scripts.py` |
| Add a new credential provider | `credentials.py` | Manual: create test project with `.dlt/secrets.toml` |

## Dependencies

**Imports from:**
- `pydantic` — model validation (`BaseModel`, `Field`, `validator`)
- `yaml` — YAML parsing in `loader.py`, `schedules.py`
- `toml` — TOML parsing in `credentials.py`
- `croniter` — cron expression validation and iteration in `schedules.py`

**Used by:**
- `dango/cli/` — loads config to drive CLI commands
- `dango/ingestion/` — reads `DataSource`, `SourceType`, `DeduplicationStrategy`, `CSVSourceConfig`
- `dango/transformation/` — reads `DataSource`, `SourceType`, `DeduplicationStrategy`
- `dango/oauth/` — uses `CredentialManager` for token storage
- `dango/web/` — serves config through API endpoints
- `dango/platform/` — reads config for Docker and watcher setup
- `dango/platform/cloud/` — reads CloudConfig for deployment operations

## Testing

- **Unit:** `pytest tests/unit/test_config_loader.py tests/unit/test_config_models.py tests/unit/test_schedules_config.py tests/unit/test_schedules_loading.py`
- **Integration:** `pytest tests/integration/test_config_loading.py`
- **Manual:** `dango config show` in a dango project directory

## Key Conventions

- **Changing a shared config file (`sources.yml`, `schedules.yml`, `project.yml`, `monitors.yml`, `.dlt/config.toml`, `.dlt/secrets.toml`, `.env`, the dbt docs yml files the MCP doc tools change):** read it INSIDE `config_transaction(project_root)` (or `ConfigLoader.config_lock()`), decide from that read, write with `write_config_text()` or a loader saver before leaving the block. Never wait for a prompt, an editor, a network call or another lock inside it. Do not add a new `save_yaml`/`write_text` of these files outside it: `test_config_writes_guard.py` fails (add to its allowlist only with a reason).
- **Rewriting a user's file:** every write that regenerates a hand-editable YAML or TOML file calls `keep_comment_copy(path, new_text)` before writing (`new_text=""` before deleting). `ConfigLoader.save_yaml()` already does. A new comment line in a Dango template of such a file must also be added to `comment_backup.py`.
- **`validate_schedules()` mixed return type:** Returns a tuple of `(errors, warnings)` where both are `list[str]`. Callers filter by string content to distinguish severity — there's no structured severity field. Structured return type deferred to Phase 8.
- **Dual cron preset drift:** `config/schedules.py` and `cli/commands/schedule.py` both define human-readable cron preset maps. Must stay in sync — see [`cli/CLAUDE.md`](../cli/CLAUDE.md) key conventions.
- **DANGO_CLOUD_MODE:** Two helpers answer different questions:
  - `is_running_on_cloud()` (`config/helpers.py`) — checks only the `DANGO_CLOUD_MODE` env var. Returns `True` when running on the cloud server. Use for lightweight checks where importing config modules is acceptable.
  - `is_cloud_deployment()` (`web/helpers.py`) — checks env var OR `cloud.yml` existence. Use for web context where the project root is available and the question is "is this project deployed to the cloud?"
  - Raw `os.environ.get("DANGO_CLOUD_MODE")` is intentional in subprocess entry points (`sync_trigger.py`, `metabase_lifecycle.py`) where importing config modules adds unnecessary overhead. These run in process-isolated contexts where the env var is the explicit signal from the parent process.

## Don't Modify

| File | Reason |
|------|--------|
| `models.py` field names | Changing field names breaks existing project.yml/sources.yml files |
| `models.py` `SourceType` enum values | Enum values are stored in user config files and referenced across modules |
| `exceptions.py` re-export shim | Exception classes are caught by name in cli/, web/, and ingestion/. Adding/removing classes here must mirror `dango/exceptions.py`. |

Carve-out for `SourceType`: a member with zero registry entry, no wizard path, and no `dlt_runner.py` handling (confirmed via grep) was never reachable and can't exist in a real persisted config, so it can be removed — the rule protects values a live config could actually contain, not dead ones (see 1.0.8-Q3's removal of `SCRAPY`).
