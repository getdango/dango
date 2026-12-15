# cli/

## Purpose

Click-based command-line interface for all Dango operations — project init, source management, sync, platform lifecycle, dbt transforms, Metabase management, and OAuth authentication.

## Files

| File | Purpose | Key Functions/Classes |
|------|---------|----------------------|
| `main.py` (125 lines) | CLI entry point, registers all commands | `cli` (Click group), `main()` |
| `__init__.py` (12 lines) | Shared `console` (Rich Console) instance | `console` |
| **commands/** | | |
| `commands/__init__.py` (4 lines) | Package marker | — |
| `commands/project.py` (307 lines) | `init`, `rename`, `info` | `init()`, `rename()`, `info()` |
| `commands/source.py` (~1160 lines) | `source` group (`add`, `list`, `remove`, `edit` (saves under the config lock only if sources.yml is unchanged since the editor opened; otherwise writes the edit to `sources.yml.edited-<time>`), `inspect-state`) + `sync` | `source`, `sync()`, `source_inspect_state()` |
| `commands/source_duplicates.py` | `dango source clear-duplicate-warning <source>` (added to the `source` group in `main.py`): removes the saved possible-duplicates warning (`utils/possible_duplicates.py`) and changes no data; a name that is not one path component is refused. `print_duplicate_warnings()` prints every saved warning for `dango status` | `clear_duplicate_warning()`, `print_duplicate_warnings()` |
| `commands/platform.py` (1136 lines) | `start`, `stop`, `status` (`status` also prints any saved possible-duplicates warning). A failed `start` stops only what the same run started (see `helpers/start_guard.py`). A busy web port where `lsof`/`ps` cannot run (Windows) aborts `start` without stopping anything: only `web.pid` with a matching process start time is reported as this project's running server | `start()`, `stop()`, `status()` |
| `commands/auth.py` (666 lines) | `auth` group (13 subcommands: enable, disable, add-user, list-users, reset-password, deactivate-user, reactivate-user, delete-user, status, unlock, change-role, audit, recover) | `auth`, `auth_enable()`, `auth_add_user()`, `auth_change_role()`, `auth_status()`, etc. |
| `commands/cleanup.py` (388 lines) | `cleanup` command — remove old log archives, dbt artifacts, Python cache | `cleanup()` |
| `commands/doctor.py` (65 lines) | `doctor` command — check credential health for all configured sources | `doctor()` |
| `commands/docker_audit.py` (~470 lines) | `docker-audit` command (1.0.8-Q8) — machine-wide diagnostic/cleanup for `dango-*` Docker resources, grouped by real Compose project identity (`com.docker.compose.project.working_dir` label) and classified orphaned / needs-attention / live. 1.0.8-Q12 added `_get_volume_labels()`, which reads back the `com.dango.project_name`/`com.dango.project_id` labels `dango init` now stamps onto the `metabase-data` volume (`templates/docker-compose.yml.j2`), so a group's identity survives its container being removed — display-only, never changes classification. Deliberately separate from `dango doctor`, which is scoped to credential health only. | `docker_audit()`, `_build_groups()`, `_get_volume_labels()`, `_remove_group()` |
| `commands/oauth.py` (842 lines) | `oauth` group (10 subcommands) | `oauth`, `oauth_setup()`, `oauth_status()`, `oauth_check()`, etc. |
| `commands/transform.py` (343 lines) | `run`, `docs`, `generate` | `run()`, `docs()`, `generate()` |
| `commands/upgrade.py` | `upgrade` command — local Dango upgrade via pip + migrations; first copies `.dango/*.db`/`*.yml` to `.dango/backups/pre-upgrade-<UTC>/` (keeps 3, aborts if the copy fails) | `upgrade()`, `get_latest_version_cached(force_refresh=)` (`upgrade` always asks PyPI; the cache is for the passive notice) |
| `commands/local_backup.py` | `backup` group: list local archives, `backup restore` (refuses, before anything changes, in a project whose `.dlt` is dlt's machine-wide folder (`ingestion/shared_dlt_folder.machine_folder_refusal()`: made in the home folder); refuses while Dango runs, a sync of any source runs (`every_source_sync_lock`, held for the whole restore) or the dbt lock is held; streams files atomically; restores only backup members, and never one with an unsafe name or a destination outside the project; works on Windows, including over read-only files). A restore that replaces the warehouse moves the dlt state aside (before the warehouse is renamed, put back if it never is) and prints `DUPLICATE_ROWS_WARNING`, also when the restore is incomplete, or fails or is interrupted (Ctrl-C) afterwards; the first error is kept, and a state directory that cannot be moved is named and fails the restore. An archive with a warehouse writes the unfinished-restore marker (`utils/restore_marker.py`) before the first file; it stays after a kill or an unmovable state directory, and no source syncs while it exists. The warehouse is recognised by where a name lands on this disk, not by exact spelling (`data/Warehouse.duckdb` is the warehouse where the disk ignores case, and so is its Windows 8.3 short name), and two archive names that are one file on this disk are refused before anything changes (a Linux server backup can hold such names) | `backup_group`, `backup_restore()` |
| `commands/local_backup_partials.py` | Helpers of `local_backup.py`: the unfinished safety copy is written as `pre-restore-<time>-<id>.tar.gz.<pid>.part` and renamed when complete; `stale_parts`/`remove_stale_parts`/`parts_notice` find and delete only Dango-named ones whose pid no longer exists (listed by `dango backup`, removed by the next restore); the cut-off-archive error text; `refusal_before_restore()` (not a `.tar.gz`, or `shared_dlt_folder.machine_folder_refusal()`) | `refusal_before_restore()`, `part_suffix()`, `finished_name()`, `stale_parts()`, `remove_stale_parts()`, `archive_error_text()` |
| `commands/local_backup_files.py` | Helpers of `local_backup.py`: which archive members a restore writes (`is_backup_member`), where they land (`member_rel_path`), which names are safe to write (`is_safe_member_path`: no `..`, no empty or `.` part (`data/./warehouse.duckdb` would be the warehouse under another spelling); on Windows also no device names, forbidden characters or trailing dot/space) and the containment check (`is_inside`: pathlib comparison of resolved paths, never string prefixes), the final rename (`replace_file`: on Windows a refused read-only plain file with no hard link is made writable and replaced once, and made read-only again if that fails; nothing else has its attributes changed), WAL sidecar clearing, the safety backup's directory walk (symlinks and Windows folder junctions left out, `is_link_or_junction`; the caller opens the archive with `dereference=True` so each hard-linked name is a regular member that a restore accepts) and the dlt state side of a restore: `RestoreState` (marker, state moved before the warehouse rename, put back or reset in a `finally`, so failures are returned instead of raised; the state is the project's own `.dlt/pipelines` (and `$DLT_DATA_DIR/pipelines` when set), which a local `begin()` first makes with copies of the project's current 1.0.14 positions (`pipeline_home.adopt_for_restore()`; over a warehouse it cannot read, nothing is copied and `.dlt/pipelines` starts empty); a folder under a shared `DLT_DATA_DIR` that another project created is kept and named (`kept_foreign`), so dlt's machine-wide folder is never moved and no stale copy of it is taken in after the restore) | `is_backup_member`, `member_rel_path`, `is_safe_member_path`, `is_inside`, `replace_file`, `clear_sidecar`, `add_tree`, `is_link_or_junction`, `RestoreState`, `reset_state_for_restored_warehouse`, `same_destination` (asks the disk, with a probe file, whether two names are one file), `warehouse_names` (also a Windows 8.3 short name of the live warehouse, by file id), `refuse_name_clashes` / `name_clash_error` / `NameClashError` (two names of the warehouse are refused too; the message says a Linux server backup can hold such names and what to do) |
| `sync_report.py` | Failure listing for `dango sync` (WP-23): `print_failed_sources` prints each failed source with its reason redacted and Rich-escaped through `utils/error_text.rich_error_text`, plain ASCII, no traceback; the sync command calls it before aborting so the exit stays 1 without a blank `Error:` line | `print_failed_sources()` |
| `commands/data.py` (445 lines) | `db` group (`status`, `clean`; `status` promises `clean` only for raw tables, since `clean` never drops orphaned `staging` ones; `status` marks a `*_pre_refresh_backup` table with a warning and a note from `ingestion/refresh_leftovers.leftover_note()` instead of the healthy mark; `clean` lists, then also clears, the local dlt state (created in this project folder) of the pipelines whose `_dlt_pipeline_state` table it drops, via `ingestion/pipeline_cleanup.py`) + `validate` | `db`, `validate()` |
| `commands/config_cmd.py` (240 lines) | `config` group (`validate`, `show`, `do-token`) | `config` |
| `commands/metabase_cmd.py` (412 lines) | `metabase` group (`save`, `load`, `refresh`, `repair-admin`) | `metabase` |
| `commands/model.py` (244 lines) | `model` group (`add`, `remove`) | `model` |
| `commands/seed.py` (135 lines) | `seed` group (`add`, `list`) — dbt seed CSV management | `seed` |
| `commands/dashboard.py` (250 lines) | `dashboard` group (`provision`) — reads the project's stored Metabase admin credential (optional `--username`/`--password` override; never prompts, 1.0.13-T4); materializes pipeline-health state via `dango.utils.pipeline_health` before provisioning (1.0.8-DASH-1) | `dashboard` |
| `commands/mcp_server.py` (~485 lines) | `mcp` group + `run` command; FastMCP stdio server with 7 read-only tools (list_sources (also returns `possible_duplicates` and its message), get_catalog, get_lineage, list_models, get_model_sql, query, get_sync_history). `query` masks PII-flagged columns by default (1.0.10-M10). `mcp_run()` calls `_check_version_compatibility()` (1.0.8-OPS-4) once at startup, stderr-only. The server `instructions` string is spot-checked (`credentials_required`, `.env`) by `tests/integration/test_mcp_stdio.py` (1.0.10-M9a1) | `mcp_group`, `mcp`, `mcp_run()` |
| `commands/mcp_debug.py` | Read-only debugging tools on the shared `mcp` instance (validate_project, get_logs, get_platform_status, get_warehouse_health). `get_platform_status` reports the dbt lock through `_lock_status`: `flock` probe on POSIX, a non-blocking one-byte `msvcrt` lock (the one `DbtLock` takes) released at once on Windows (`_probe_windows_lock`); `held` is None only when the Windows probe itself fails. The probe never creates, truncates or unlinks the lock file. No stdout writes | `_lock_status()`, `_probe_windows_lock()`, the 4 tools |
| `commands/mcp_docs.py` (1.0.10-M11, ~500 lines) | Documentation tools on the shared `mcp` instance: `get_table_schema` (moved from mcp_server.py; now returns table/column descriptions + data_tests from model docs or `sources_<source>.yml`), `get_model_docs`, `get_source_docs` (labels `.dango/sources.yml` vs dbt source descriptions), `update_source_table_docs` (merge-edits a raw table entry in `sources_<source>.yml`; the generator never overwrites that file), `docs_coverage` (same TODO patterns as `dango validate`), `generate_docs` (`dbt docs generate` under `DbtLock`, 30 s acquire). Model/column docs are written with `update_model`. No stdout writes | `get_table_schema()`, `get_model_docs()`, `get_source_docs()`, `update_source_table_docs()`, `docs_coverage()`, `generate_docs()` |
| `commands/mcp_governance.py` (~270 lines) | Governance tools registered onto the shared `mcp` FastMCP instance (get_schema_drift, accept_schema_drift, get_pii_findings, scan_pii, list_pii_overrides, set_pii_override, delete_pii_override) plus `_mcp_pii_mask_columns()`, which `query()` uses to mask PII-flagged columns by output name (opt out: `api.mcp_mask_pii: false`). `set_pii_override`/`delete_pii_override` can only tighten classification (pii), never unmask | `_mcp_pii_mask_columns()`, the 7 tools |
| `commands/mcp_operations.py` | Operate tools registered onto the shared `mcp` FastMCP instance (run_sync, run_transform, run_doctor). `run_sync` mirrors `dango sync` (1.0.10-M4) and first calls `telemetry.refresh_dlt_telemetry`, so a dlt telemetry opt-out made while the server runs applies to its next sync. `run_transform` mirrors `dango run` (1.0.10-M6b): DbtLock, cloud Metabase stop/start, `finalize_dbt_build` (model status, schema.yml sync, Metabase), and returns ANSI-stripped `output` plus structured `results` (`results.failed` names failing models/tests) and `post_build`; any failing test reports `failed`. No stdout writes. `run_transform` redacts the dbt `output` before cutting it | `run_sync()`, `run_transform()`, `run_doctor()` |
| `commands/mcp_sources.py` (~375 lines) | Source tools registered onto the shared `mcp` FastMCP instance: `list_source_types`, `get_source_setup_schema`, `create_source` (validated via `setup_service`; `file_path` copies a local file into `data/uploads/<source>/`, a differing `config.directory` is rejected; the legacy `csv` type is rejected with a `local_files` hint, and `get_source_setup_schema("csv")` adds `use_instead`), `update_source`, `set_source_enabled`, `remove_source` (dry_run/force), `validate_source` (readiness via `setup_lifecycle.credential_requirements`; additive `checks` key: ready = configured + env vars present, connectivity is OAuth-only). Never accepts secrets; returns `credentials_required` + `next_steps`. Replaces the bare-entry `add_source` and the old `mcp_mutations.py` (1.0.10-M3b); successful writes add `git_warning` | `list_source_types()`, `get_source_setup_schema()`, `create_source()`, `update_source()`, `set_source_enabled()`, `remove_source()`, `validate_source()` |
| `commands/mcp_models.py` (1.0.10-M6a) | Model tools on the M5 model service (create_model, update_model, validate_model, remove_model). Thin layer: `ModelServiceError.errors` returned verbatim as `{"error", "errors"}`; `remove_model` uses `lock_source="mcp"`, `lock_timeout=30` and refreshes Metabase after a table drop; writes add `git_warning`. No stdout writes | `create_model()`, `update_model()`, `validate_model()`, `remove_model()` |
| `commands/mcp_schedules.py` (1.0.10-M1) | Schedule lifecycle MCP tools (list_schedules, add_schedule, update_schedule, set_schedule_enabled, remove_schedule, reload_schedules). Every mutation attempts to reload THIS project's running scheduler (gated on `.dango/web.pid` identity, not just an open port) and reports `activation` = reloaded / server_not_running / reload_failed, plus `next_run`. No stdout writes (stdio JSON-RPC) | `list_schedules()`, `add_schedule()`, `update_schedule()`, `set_schedule_enabled()`, `remove_schedule()`, `reload_schedules()` |
| `commands/mcp_remote.py` (1.0.10-M8) | Remote MCP tools over SSH (remote_status, remote_logs, remote_history, remote_query, remote_sync, remote_push). `remote_status` adds `restore_unfinished` (the text of `platform/cloud/restore_pipeline_state.server_restore_notice`) while a server restore's marker is there. Reuses `remote_mgmt._make_ssh_manager` (pinned known_hosts) and the CLI's command strings; query/PII-names run as `sudo -u dango` (WAL ownership). Query is PII-masked (local ∪ server names, fail closed); logs redacted + capped; push defaults to dry-run, real push needs `confirm=True`, guardrails enforced, never forced. `remote_sync` with `wait` returns the server's result, or status `unknown` when none is read (`failed` only when the command ended with exit 1-127 and printed nothing) | the 6 tools |
| `commands/mcp_setup.py` (~460 lines) | `mcp setup` / `mcp status` / `mcp remove` subcommands (registers onto `mcp_group` from mcp_server.py) (1.0.8-OPS-4). Claude Code goes through the client's own `claude mcp add/get/remove --scope local` CLI (subprocess), not a hand-written file; Cursor writes a project-scoped, git-committable `.cursor/mcp.json` (bare `dango` + `${workspaceFolder}` substitution); Windsurf keeps the global hand-written-file fallback (`_write_mcp_config()`/`_remove_mcp_config()`/`_atomic_write_json()`) with `DANGO_PROJECT_ROOT` injected, since it has no project-scoped config at all | `mcp_setup()`, `mcp_status()`, `mcp_remove()`, `_resolve_dango_cmd()`, `_write_mcp_config()`, `_remove_mcp_config()` |
| `commands/mcp_helpers.py` (~285 lines) | Plain-function helpers (`_infer_layer(name, file_path)` labels by models/<layer>/ directory first, then name prefix) for the MCP read tools (project root, SELECT-only SQL validation that fails closed without sqlglot, retry-on-lock connect to the locked query connection from `utils/query_connection.py`, blocking query execution) plus `_git_warnings()` (1.0.8-OPS-3) shared by the source/schedule/model tools — split out of mcp_server.py, not a Click module. `fastmcp_without_dotenv()` wraps the `from fastmcp import FastMCP` line in mcp_server.py: fastmcp reads `./.env` when imported (every `dango` command imports it through `main.py`), so a stray non-UTF-8 file in the working directory used to crash them all; the context manager sets `FASTMCP_ENV_FILE` to empty for the import and removes it again; a `FASTMCP_ENV_FILE` the user set is left untouched (their file is honoured). `_get_project_root()` prefers the `DANGO_PROJECT_ROOT` env var over cwd-walking (1.0.8-OPS-4, set by `dango mcp setup`'s config entries); `_check_version_compatibility()` (1.0.8-OPS-4) is a one-time startup check in `mcp_run()`, not part of `_get_project_root()` itself | `_get_project_root()`, `_safe_error()` (every MCP tool error text goes through it: the project's secret values and secret patterns masked, patterns only without a project), `_check_version_compatibility()`, `_validate_select_only()`, `_connect_readonly_with_retry()`, `_execute_query_sync()`, `_git_warnings()`, `fastmcp_without_dotenv()` |
| `commands/remote.py` (703 lines) | `remote` group → `push`, `rollback`, `firewall`, `domain` subgroups + management commands. A push refused because the deploy lock is held (`DeployLockHeldError`) prints no rollback hint, since nothing changed | `remote`, `remote_push()`, `remote_rollback()`, `firewall`, `domain` |
| `commands/migrate.py` | `migrate` group (`status`, `run`) | `migrate` |
| `commands/serve.py` (382 lines) | `serve` production foreground server with `--workers` option; binds 127.0.0.1 on a cloud server or when local auth is explicitly off and no `--host` is given (see `helpers/bind_host.py`). Metabase setup failure is non-fatal (prints warning, continues to uvicorn). Detects (never repairs) a lost Metabase admin credential: `missing`/`unreadable` print the repair commands synchronously (no HTTP); `rejected` is checked by a daemon thread started just before uvicorn (polls `/api/health` up to 180 s, then one login; silent if Metabase never becomes healthy). Runs only when the credential migration returned `not_required` (at most one login per start). | `serve()` |
| `commands/deploy.py` (1082 lines) | `deploy` group (wizard default, --byos, destroy). BYOS destroy checks for mounts (`platform/cloud/destroy_guard.py`) before anything is stopped and again before each recursive delete; the Docker teardown (`platform/cloud/destroy_teardown.py`) must succeed and leave no container or volume of the project; then the backup timer, sudoers rules, compose helper, runner users and their network rules are removed (`platform/cloud/destroy_leftovers.py`; a runner account Dango did not create is kept and printed as a `Note:`); a refusal, unfinished teardown, failed delete, lost or missing SSH access exits non-zero and keeps `.dango/cloud.yml` | `deploy`, `deploy_destroy()` |
| `commands/deploy_wizard.py` (923 lines) | Interactive wizard steps 1-8 + BYOS wizard + non-interactive | `run_wizard()`, `run_non_interactive()`, `WizardConfig`, `run_byos_wizard()`, `run_byos_non_interactive()`, `BYOSConfig` |
| `commands/deploy_provision.py` (1000 lines) | Provisioning orchestration (DO + BYOS) + cleanup | `run_provisioning()`, `run_byos_setup()`, `ProvisionResult`, `BYOSResult`, `_ResourceTracker` |
| `commands/remote_env.py` | `remote env` subgroup (set, get, list, delete) | `env` (Click group) |
| `commands/remote_upload.py` | `remote upload LOCAL [REMOTE]` — one file into the server's `data/` (dango SSH user, `.part` then `mv -fT`, 2 GiB cap, never `warehouse.duckdb*` or `data/.tmp`) | `remote_upload()`, `resolve_remote_target()` |
| `commands/remote_ops.py` | `remote upgrade`, `remote resize`, `remote migrate` (switched off in 1.0.14: refuses before any config or network access and prints the manual steps) | `remote_upgrade()`, `remote_resize()`, `remote_migrate()`, `MIGRATE_OFF_MESSAGE` |
| `commands/orphan_notice.py` | Warning (never deletes, never blocks) listing DigitalOcean droplets tagged `dango` that this project's `cloud.yml` does not name; run at the start of a DigitalOcean `dango deploy` and in `dango remote status`; silent with no token or on API failure | `warn_untracked_droplets` |
| `commands/remote_power.py` | `remote power-on` (DigitalOcean API; works when SSH cannot connect) + power-state lookups used by `remote status`/`resize`; registered by the top-level import in `remote_ops.py` | `remote_power_on()`, `lookup_power_state()`, `refuse_if_powered_off()` |
| `commands/remote_backup.py` | `remote backup` subgroup (list, enable, disable, download, restore); `enable` writes the Spaces destination the server lacks to its `.env`; restores show the secrets reminder before asking and name what to re-enter afterwards | `backup_group` |
| `commands/backup_notices.py` | What the CLI says about backups: the off-site line (`remote backup`, `enable`, `remote status` panel), the reminder before `deploy destroy` / `remote resize` / `remote backup restore` that `.env` and `.dlt/secrets.toml` are not in backups (names only), and the names to re-enter after a download or restore | `print_offsite_from_stdout`, `backup_status_lines`, `print_secrets_reminder`, `print_reenter`, `secrets_reminder_lines` |
| `commands/remote_auth.py` (~217 lines) | `remote auth` subgroup (add-user, list-users, remove-user, reset-password) | `auth_group` |
| `commands/remote_mgmt.py` | `remote status`, `remote logs`, `remote ssh`, `remote query`, `remote history`. When dango-web is `inactive` or `failed`, `remote status` says the site is stopped and gives `dango remote repair`; if a restart guard is pending (`platform/cloud/service_guard.guard_pending`) it first says a push, restore or backup may still be running. A server restore's unfinished-restore marker is shown in red with its way out (`platform/cloud/restore_pipeline_state.server_restore_notice`) | `remote_status()`, `remote_logs()` |
| `commands/remote_metabase_admin.py` (1.0.13-T8) | `remote metabase-repair-admin` — runs `dango metabase repair-admin` on the server over SSH as `dango` with `DANGO_CLOUD_MODE=true` (command from `metabase_credential_state.cloud_repair_admin_command()`), `--yes/-y`, 900 s timeout, prints the server's one-line outcome with markup disabled; aborts on failure | `remote_metabase_repair_admin()` |
| `commands/remote_sync.py` | `remote sync` — trigger data syncs on cloud server via SSH; without `--wait` builds a launcher script via `platform/cloud/remote_launch.py` (`cd` guard in the foreground, only the sync command backgrounded, 2 s liveness check) and sends it as `sh -c`; a bad path or an early exit within the grace period exits 1 with the remote message, a later failure is only visible via `remote status`; a `CloudSSHError` is reported without a traceback. With `--wait` the result is the server's last `{"record_id": ...}` line among the sync's other output (`read_sync_result()`, shared with MCP `remote_sync`); exit 0 only for a `success` result from a command that exited 0, exit 1 for `failed`, and exit 1 with "outcome unknown" when no result is read. Server output other than the result line is printed as is. The server command (`server_sync_command()`, shared with MCP `remote_sync`) runs the sync under the server's limit: `runuser -u dango -- timeout --kill-after=60 3600 ...` (`sync_deadline.server_limit_prefix`), since closing the SSH connection does not stop it; exit 124 is reported as failed, stopped at the limit (`stopped_at_server_limit()`); exit 137 (killed: by the limit after its grace, or by anything else) stays "outcome unknown" with a hint that names the limit (`killed_on_server()`) | `remote_sync()`, `read_sync_result()`, `server_sync_command()`, `stopped_at_server_limit()`, `killed_on_server()` |
| `commands/remote_consts.py` | Leaf module (no `dango.cli.commands` imports) with the server-side constants the `remote_*` modules share (`_VENV_PYTHON`, `_PROJECT_ROOT`, `SERVICE_ENV`), so any `remote_*` module can be imported first without a circular import (`tests/unit/test_remote_module_import_order.py`). `remote_power.py` imports the `remote` group after its helpers for the same reason | `_VENV_PYTHON`, `_PROJECT_ROOT`, `SERVICE_ENV` |
| `commands/schedule.py` (972 lines) | `schedule` group (add, list, remove, status, enable, disable, webhook). Supports SYNC, SYNC_ONLY, DBT, and SCRIPT types. | `schedule`, `schedule_add()`, `schedule_list()`, `schedule_status()`, `schedule_webhook()` |
| `commands/schedule_webhook.py` (229 lines) | `schedule webhook` subgroup (add, list, remove, test). `test` prints one error line for any failure, including an address httpx cannot read (`InvalidURL`, which is not an `HTTPError`) | `webhook_group` |
| `commands/governance.py` (220 lines) | `governance` group (accept, drift-report, pii-report, pii-set, pii-list) | `governance`, `accept()`, `drift_report()`, `pii_report()`, `pii_set()`, `pii_list()` |
| `commands/notebook.py` (~209 lines) | `notebook` group (new, open) | `notebook`, `notebook_new()`, `notebook_open()` |
| `commands/snapshot.py` (383 lines) | `snapshot` group (add, list, run, db) | `snapshot`, `snapshot_add()`, `snapshot_list()`, `snapshot_run()`, `snapshot_db()` |
| `commands/analyze.py` (~97 lines) | `monitor` group + `analyze` alias | `monitor` (group), `monitor_run()`, `analyze()` |
| `commands/dev.py` (~429 lines) | `dev` group (default run + clean) — branch-based dbt development | `dev` (group), `dev_clean()` |
| `commands/web.py` (166 lines) | `web` dev server command; binds 0.0.0.0, or 127.0.0.1 when local auth is explicitly off and no `--host` is given | `web()` |
| `commands/telemetry.py` (~250 lines) | `telemetry` group (status, on, off) — unified write-through control for Dango, dbt, dlt, and Metabase telemetry | `telemetry`, `telemetry_status()`, `telemetry_on()`, `telemetry_off()` |
| **Wizards** | | |
| `init.py` (1585 lines) | Project initialization wizard, incl. first-run telemetry consent prompt. Before anything else (also with `--force`) it refuses a folder `ingestion/shared_dlt_folder.unsafe_project_folder()` names (the home folder, the top of a file system, a folder holding or inside dlt's machine-wide folder or `DLT_DATA_DIR`): the project's `.dlt/pipelines` would be a folder other dlt pipelines use; nothing is written; for a project an earlier version made there it also prints `MOVE_PROJECT_TEXT` | `ProjectInitializer` |
| `init_guard.py` | Check run before `dango init` writes anything in a folder that is not a Dango project: lists existing files init would replace with other content (`--force` does not override), and holds the fixed file contents init writes so the two cannot differ. A new file that init writes without an exists check must be added here | `files_init_would_replace()`, `packaged_template()`, `PRE_COMMIT_CONFIG`, `SCHEMA_MACRO`, `GENERATED_FILES` |
| `init_force.py` | `dango init --force` on an existing project: keeps `project.yml`, `sources.yml` and `monitors.yml` (no wizard), and copies every other file the run may rewrite to `.dango/backups/init-force-<UTC>/` before the first write (and before the rollback snapshot, so a rollback never removes the copies). Stops without changing project files if the configuration cannot be read or a copy fails. Also holds the "already exists" message. The driver jar is not copied. A failed run copies the saved files back, first saving any live file that differs under `<copies>/live-at-failure/` (no save, no overwrite), and prints the folders | `refuse_existing_project()`, `load_kept_config()`, `save_copies()`, `finish_force_rollback()`, `save_project_config()` |
| `init_rollback.py` (~255 lines) | Pre-init snapshot and created-only rollback for `dango init`: removes only paths this run wrote: a new path inside the write directories is removed only when `made_by_init` says init writes it (`INIT_WRITTEN`, the output folders in `GENERATED_TREES` when this run made them, and the `CREATED_IF_MISSING` files this run created by exclusive create, recorded in `created`); a new folder init makes is removed once empty; anything else new (a file another program saved meanwhile) stays with a "Kept" line (A02); it also restores small pre-existing files init rewrote (bytes and mode, up to `MAX_RESTORE_BYTES`; found by asking the disk for the name, so a differently capitalised file on a case-ignoring disk is included); never follows symlinks. With `existing_project=True` (`--force`) it removes only new top-level files init wrote, never a folder or anything inside one | `take_snapshot()`, `rollback_to_snapshot()`, `made_by_init()`, `InitSnapshot`, `WRITE_DIRS`, `INIT_FILES`, `CREATED_IF_MISSING`, `INIT_WRITTEN`, `MAX_RESTORE_BYTES` |
| `wizard.py` (307 lines) | Interactive setup wizards | `ProjectWizard` |
| `source_wizard.py` (2413 lines) | Source configuration wizard. `run()` calls `_print_git_warnings()` (1.0.8-OPS-3) right after the intro panel | `add_source()` |
| `model_wizard.py` (510 lines) | dbt model creation wizard (template, collision check and `dbt parse` delegate to `transformation/model_service.py`). `run()` calls `_print_git_warnings()` (1.0.8-OPS-3) right after the intro banner | `add_model()` |
| **Helpers** | | |
| `utils.py` (164 lines) | Display helpers + project context; `stdin_is_interactive()` is the check `dango sync` uses for its prompts (stdin open and a terminal; on Windows also a console, since the NUL device says it is a terminal): `--full-refresh` without `--yes` fails fast when there is no terminal, the first-sync scope prompt takes its default (yes) instead of waiting; `require_push_platform()` makes `dango deploy` and `dango remote push` exit with a WSL message on native Windows, before any key or server is made | `require_project_context()`, `stdin_is_interactive()`, `require_push_platform()` |
| `date_format_prompt.py` | The source wizard's date check: samples the first CSV files of a csv / local_files source and, when dates could be read day first or month first (or have two-digit years), shows the column and example values and asks which; the default keeps current behaviour. The layout comes from every sampled value of every column the setting would govern; when they are not all written one way (a two- and a four-digit year, two separators, another date layout) it offers nothing and says to set the format by hand. Returns `date_format` / `timestamp_format` for `sources.yml` | `ask_date_formats()`, `find_date_columns()` |
| `validate.py` (~1100 lines) | Project validation logic | `validate_project()` |
| `validate_script_env.py` (1.0.14-C6-P6) | Warning-only AST checks on `scripts/*.py`: literal env reads not declared in `.dango/scripts.yml` `env:`, declared names missing from `.env`, apparent warehouse writes without `warehouse: write`. Returns `(name, status, message)` tuples; one call from `ProjectValidator.validate_all` | `check_script_env()` |
| `scaffold.py` (~320 lines) | Declarative inventory (`SCAFFOLD_ITEMS`) of the files `dango init` writes and which of `start`/`sync`/`run`/`validate`/`web` needs each (WP-21). `check_scaffold(root, command)` is read-only and returns missing/unusable items with the exact fix; `enforce_scaffold()` is what `start`, `sync` and `run` call: empty directories (`data/`, `.dlt/`) and `dbt/profiles.yml` (a git clone has none: Dango's .gitignore lists it; rendered by `transformation/dbt_profile.py` from the `profile:` in `dbt/dbt_project.yml`, exactly as `dango init` writes it; refused with the reason when that file names no plain profile) are recreated silently, a missing `Dockerfile.metabase`/`entrypoint.sh` only after `--yes` or a yes at the prompt (written with exclusive create, never over an existing file), anything else prints the fix and `click.Abort()`s before Docker, dbt or loading runs. `report_scaffold()` only prints what is missing (used by `sync --dry-run`, which must change nothing); a failed recreate (read-only folder) prints the path and reason and aborts. `validate` adds `Scaffold: <path>` rows, including an advisory one for `dbt/macros/get_custom_schema.sql` that nothing else enforces or recreates | `SCAFFOLD_ITEMS`, `check_scaffold()`, `enforce_scaffold()`, `report_scaffold()`, `restore_scaffold()`, `ScaffoldReport` |
| `db_helpers.py` (11 lines) | Re-exports from `utils/db_health.py` for backwards compatibility | `build_schema_table_mapping()`, `is_table_configured()` |
| `env_helpers.py` (328 lines) | `.env` file management (atomic write via owner-only `.env.<hex>.tmp`, git-ignored by `.env*.tmp`) | `create_env_template()`, `validate_env_file()`, `guide_env_setup()` |
| `oauth.py` (439 lines) | OAuth CLI flows | `authenticate_facebook()`, `authenticate_google()`, `check_token_expiry()` |
| `schema_manager.py` | dbt `schema.yml` auto-generation; `update_model_schemas()` returns the models whose file could not be saved (full disk, read-only file; each file unchanged); each model's file is read, changed and written under `config_transaction` (the DuckDB lookup comes first), because the MCP doc tools write the same file | `update_model_schemas()` |
| `helpers/__init__.py` (6 lines) | Package marker | — |
| `helpers/port_manager.py` (49 lines) | Port checking | `check_port_in_use()` |
| `helpers/process_manager.py` (345 lines) | FastAPI server process management. The server runs as `python -m dango.web.uvicorn_masked dango.web.app:app` (secrets masked in `web.log`). `web.pid` is written as soon as the server process is created (and removed again, only if it still names that process, when it exits at once). It raises `ServerAlreadyRunningError` when `web.pid` names a live server. Without a PID file the port fallback of `stop_fastapi_server()` needs `lsof`/`ps`, so it finds nothing on Windows | `start_fastapi_server()` |
| `helpers/start_guard.py` (~100 lines) | What `dango start` says and undoes when it cannot go on: aborts without stopping anything when the warehouse is locked by another process, or when `web.pid` names a live server and the configured port is free (checked before any container step); rolls back only the services this run started; port-freeing advice comes from `utils/port_advice.py` | `StartedServices`, `abort_if_server_running()`, `abort_if_warehouse_locked()`, `roll_back_started()`, `port_cleanup_lines()` |
| `helpers/bind_host.py` (74 lines) | Bind address for `dango web` and `dango serve` (WP-61a): `resolve_bind_host(project_root, explicit_host, default_host=...)` returns 127.0.0.1 plus one notice when no `--host` was given and `.dango/auth.yml` explicitly says `enabled: false` (read with `auth.admin.is_auth_explicitly_disabled`: a missing, empty or unreadable file never counts); an explicit non-loopback `--host` with auth off gets one warning and is still honoured; cloud mode and auth-on projects keep the caller's default | `resolve_bind_host()`, `BindDecision`, `is_loopback_host()` |

## Architecture

### Command Hierarchy

```
dango (top-level group)
├── init, rename, info          ← commands/project.py
├── start, stop, status         ← commands/platform.py
├── serve                       ← commands/serve.py
├── upgrade                     ← commands/upgrade.py
├── cleanup                     ← commands/cleanup.py
├── doctor                      ← commands/doctor.py
├── docker-audit                ← commands/docker_audit.py
├── sync                        ← commands/source.py
├── run, docs, generate         ← commands/transform.py
├── validate                    ← commands/data.py
├── web                         ← commands/web.py
├── source (group)              ← commands/source.py
│   ├── add, list, remove, edit, inspect-state
│   └── clear-duplicate-warning ← commands/source_duplicates.py
├── config (group)              ← commands/config_cmd.py
│   ├── validate, show, do-token
├── db (group)                  ← commands/data.py
│   ├── status, clean
├── auth (group)                ← commands/auth.py
│   ├── enable, disable, add-user, list-users, reset-password,
│   │   deactivate-user, reactivate-user, delete-user, status,
│   │   unlock, change-role, audit, recover
├── oauth (group)               ← commands/oauth.py
│   ├── status, setup, check, list, remove, refresh,
│   │   facebook_ads, google_sheets, google_analytics, google_ads
├── model (group)               ← commands/model.py
│   ├── add, remove
├── seed (group)                ← commands/seed.py
│   ├── add, list
├── dashboard (group)           ← commands/dashboard.py
│   ├── provision
├── mcp (group)                 ← commands/mcp_server.py
│   ├── run                     ← commands/mcp_server.py (FastMCP stdio server; read tools in mcp_server.py,
│   │                              source tools in commands/mcp_sources.py, docs tools in commands/mcp_docs.py, helpers in commands/mcp_helpers.py)
│   └── setup, status, remove   ← commands/mcp_setup.py
├── migrate (group)             ← commands/migrate.py
│   ├── status, run
├── remote (group)              ← commands/remote.py
│   ├── push, rollback          ← commands/remote.py
│   ├── status, logs, ssh, query, history ← commands/remote_mgmt.py
│   ├── sync                     ← commands/remote_sync.py
│   ├── upload                   ← commands/remote_upload.py
│   ├── upgrade, resize, migrate (off) ← commands/remote_ops.py
│   ├── metabase-repair-admin    ← commands/remote_metabase_admin.py
│   ├── repair, reset-metabase   ← commands/remote_repair.py (repair first checks, without waiting, that no restore copy holds its staging lock (`service_guard.restore_copy_refusal`) and refuses before it changes anything while one does, or when the check cannot run; repair's remote schema scan resolves admin credentials through `dango.security.metabase_config`, with cloud mode explicit because SSH does not inherit the systemd environment; `reset-metabase` deletes `metabase.yml` and the saved credential only after `platform/cloud/metabase_volume.py` proves the old volume is gone)
│   ├── env (subgroup)          ← commands/remote_env.py
│   │   ├── set, get, list, delete
│   ├── auth (subgroup)         ← commands/remote_auth.py
│   │   ├── add-user, list-users, remove-user, reset-password
│   ├── firewall (subgroup)     ← commands/remote.py
│   │   ├── list, allow-ip, allow-all
│   ├── domain (subgroup)       ← commands/remote.py
│   │   ├── set, remove
│   └── backup (subgroup)       ← commands/remote_backup.py
│       ├── list, enable, disable, download, restore
├── schedule (group)            ← commands/schedule.py
│   ├── add, list, remove, status, enable, disable
│   └── webhook (subgroup)      ← commands/schedule_webhook.py
│       ├── add, list, remove, test
├── deploy (group)              ← commands/deploy.py
│   ├── (default)  interactive wizard (DO or BYOS) → deploy_wizard.py + deploy_provision.py
│   ├── --byos     deploy to existing server (any provider)
│   └── destroy    tear down cloud infrastructure (DO resources or BYOS config)
├── dev (group)                 ← commands/dev.py
│   ├── (default)  run dbt against copy of production DB
│   └── clean      remove dev artifacts (.dango/dev/)
├── analyze                     ← commands/analyze.py (alias for monitor run)
├── monitor (group)             ← commands/analyze.py
│   ├── run
├── snapshot (group)            ← commands/snapshot.py
│   ├── add, list, run, db
├── governance (group)          ← commands/governance.py
│   ├── accept, drift-report, pii-report, pii-set, pii-list
├── notebook (group)            ← commands/notebook.py
│   ├── new, open              (default invocation lists notebooks)
├── metabase (group)            ← commands/metabase_cmd.py
│   ├── save, load, refresh
└── telemetry (group)           ← commands/telemetry.py
    ├── status
    ├── on   [--all | --provider dango|dbt|dlt|metabase]
    └── off  [--all | --provider dango|dbt|dlt|metabase]
```

## Seeds vs CSV Data Source

| | dbt Seed | CSV Data Source |
|---|---|---|
| **Use when** | Static reference data (lookup tables, mappings, constituent lists) | Regularly updated data from external exports |
| **Added via** | `dango seed add` | `dango source add` → CSV type |
| **Lands in** | `seeds` schema | `raw_<source>` schema |
| **Refreshed by** | `dbt seed` (runs before dbt models) | `dango sync <source>` |
| **Version controlled** | Yes — CSV committed to `dbt/seeds/` | No — file dropped in `data/uploads/` |
| **Reference in models** | `{{ ref('seed_name') }}` directly in mart/intermediate | `{{ ref('stg_source__table') }}` via auto-generated staging |
| **Staging wrapper?** | Never — reference seed directly | Auto-generated by Dango |
| **Raw layer?** | None — seeds land directly in `seeds` schema | `raw_<source>` tables created by dlt |

**Rule of thumb:** If the data changes regularly and comes from an external system, use a CSV source. If it's reference data you maintain (e.g. a list of stock tickers, a country code table), use a seed.

### Patterns

- **Lazy imports:** All command functions use `from dango.xxx import ...` inside the function body, not at module level. This prevents circular imports and speeds up CLI startup.
- **Shared console:** All command modules import `console` from `dango.cli` for Rich terminal output.
- **Project root via context:** `ctx.obj["project_root"]` is set by the top-level `cli` group in `main.py` (via `dango.config.helpers.find_project_root`).
- **Cross-file command registration:** `remote_auth.py`, `remote_mgmt.py`, `remote_ops.py`, `remote_env.py`, `remote_backup.py`, `remote_repair.py`, `remote_sync.py`, and `remote_upload.py` import `remote` from `remote.py` and register commands via `@remote.command()` / `@remote.group()`. Registration is triggered by bottom-of-file imports in `remote.py`. Same pattern for `mcp`: `mcp_setup.py` imports `mcp_group` from `mcp_server.py` and registers `setup`/`status`/`remove` via `@mcp_group.command()`; `mcp_sources.py` imports `mcp` (the FastMCP instance, not the Click group) from `mcp_server.py` and registers its source tools via `@mcp.tool()`; both are triggered by bottom-of-file imports in `mcp_server.py`. `mcp_helpers.py` is a *different* kind of split — plain functions, no Click decorators, imported normally at the top of `mcp_server.py` (not bottom-of-file, no registration side effect involved). All three splits exist to stay under the 500-line file-size check.
- **MCP tool functions are plain functions, not wrapped:** `@mcp.tool()` (fastmcp) returns the original function unchanged — call `mcp_server.get_catalog()` / `mcp_docs.get_table_schema()` (read tools) or `mcp_operations.run_sync()` / `mcp_sources.create_source()` etc. (mutation tools) directly in tests, no `.fn` unwrapping needed. All `dango.*` imports inside MCP tool bodies must stay lazy (never at module top level) — the server communicates over stdio and any stray stdout write corrupts the JSON-RPC protocol. `list_sources` and `query` are `async def` tools (fastmcp supports both sync and async tools natively) — call them with `await` under `@pytest.mark.anyio`, matching the pattern in `test_rate_limit_proxy.py`. Prefer `async def` over a sync tool doing `asyncio.run()` internally: the latter only works because fastmcp currently dispatches sync tools to a worker thread by default (`run_in_thread=True`, undocumented in our code) — an `async def` tool awaits directly on fastmcp's own loop with no such dependency.
- **Two SSH users:** `root` for system ops (backup, rollback, domain, server setup) via `load_cloud_config_with_ssh()` in `cli/utils.py`. `dango` for project file ops (.env, .dlt/secrets.toml) via `_ssh_connect_or_fail()` in `remote.py`.

### Key conventions

- **Dual cron preset drift risk:** Both `config/schedules.py` and `cli/commands/schedule.py` define human-readable cron preset maps (e.g., "every 6 hours" → `0 */6 * * *`). These must stay in sync — changes to one without updating the other cause inconsistent behavior between CLI and config validation.

### Known pre-existing bugs

None currently tracked. The `lock.release()` bug in `source.py` and `transform.py` was fixed in P5-008 (added `lock._acquired` guard).

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Add a new top-level command | Create in `commands/`, register in `main.py` via `cli.add_command()` | `pytest tests/unit/test_cli_commands.py` |
| Add subcommand to existing group | Add to relevant `commands/*.py` | `dango <group> --help` |
| Add a new command group | Create in `commands/`, register in `main.py` | `dango <group> --help` |
| Modify source wizard | `source_wizard.py` | `dango source add` |
| Add new project init step | `init.py` (`ProjectInitializer`) | `dango init` in temp dir |
| Modify validation logic | `validate.py` | `dango validate` |

## Dependencies

**Imports from:**
- `click` — command framework
- `rich` — terminal output (`Console`, `Panel`, `Table`)
- `inquirer` — interactive prompts (wizards)
- `dango.config/` — `ConfigLoader`, models, helpers (most commands)
- `dango.ingestion/` — `run_sync`, source registry (source commands)
- `dango.oauth/` — `OAuthManager`, providers, storage (auth commands)
- `dango.transformation/` — `DbtModelGenerator` (transform commands)
- `dango.visualization/` — `DashboardManager`, metabase functions (dashboard/metabase commands)
- `dango.platform/` — `DockerManager`, `NetworkConfig`, watcher lifecycle (platform commands)
- `dango.utils/` — `DbtLock`, process utilities, `dbt_status` (various commands)
- `dango.web/` — app instance (web dev command)

**Used by:**
- `pyproject.toml` entry point: `dango = "dango.cli.main:cli"`
- No other dango modules import from `cli/` (Level 3 = top of hierarchy)

## Testing

- **Unit:** `pytest tests/unit/test_cli_commands.py`
- **Manual:** `dango --help`, `dango <command> --help`, run commands in a test project

## Don't Modify

| File | Reason |
|------|--------|
| `main.py` command registration order | Groups and commands are registered in logical order for `--help` output |
| Click context pattern (`ctx.obj`) | All commands depend on `project_root` from context |
| Lazy import pattern in commands | Prevents circular imports and speeds up CLI startup |
