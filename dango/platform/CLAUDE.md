# platform/

## Purpose

Docker service lifecycle, file watching, job scheduling, and platform startup helpers. Shared between local (`dango start`) and cloud (`dango serve`, TASK-026) startup flows.

## Directory Layout

```
platform/
├── __init__.py          # Re-exports DockerManager, ServiceStatus (unchanged)
├── __main__.py          # python -m dango.platform → runs watcher_runner
├── docker.py            # DockerManager, ServiceStatus (shared local + cloud)
├── compose_exec.py      # Compose wrapper: root-owned helper when the marker exists, else direct docker compose
├── run_as.py            # Runs user code as a restricted OS user when the runner marker exists, else legacy argv/env (inert until wired)
├── CLAUDE.md            # This file
│
├── common/              # Shared startup logic (local + cloud reuse)
│   ├── __init__.py
│   ├── startup_prologue.py # serve + web shared prologue (env, alignment, rotation, migrations, schemas)
│   └── startup.py       # run_pending_migrations, ensure_dbt_schemas,
│                        # ensure_duckdb_driver, start_docker_services,
│                        # setup_metabase_if_needed, import_dashboards
│
├── local/               # Local-only components (nginx, file watcher)
│   ├── __init__.py
│   ├── network.py       # NetworkConfig, NginxManager, HostsManager
│   ├── watcher.py       # DebouncedFileHandler, FileWatcher, MultiTargetWatcher
│   ├── watcher_lifecycle.py  # start/stop/status for watcher subprocess
│   └── watcher_runner.py    # Background watcher process entry point
│
├── sync_process.py      # Subprocess launch + polling for process-isolated syncs (R10-N)
├── sync_stop.py         # Stop a sync subprocess (and its descendants) the caller has given up on
├── sync_deadline.py     # Time limits that the process starting a sync enforces (schedule, web UI, watcher)
├── scheduling/          # APScheduler-based job scheduling (TASK-036+)
│   ├── __init__.py      # Re-exports SchedulerService, ResilienceConfig, run_with_resilience, history functions
│   ├── CLAUDE.md        # Scheduling module navigation doc
│   ├── scheduler.py     # SchedulerService (lifecycle, events, cancellation, async bridge)
│   ├── resilience.py    # Resilience: retry, timeout, cancellation (extracted from scheduler.py)
│   ├── history.py       # Execution history tracking (TASK-039)
│   ├── jobs.py          # Module-level job functions (pickle-safe)
│   └── sync_trigger.py  # Subprocess entrypoint for manual + UI + scheduler syncs
│
├── notifications/       # Webhook notification infrastructure (TASK-043+)
│   ├── __init__.py      # Re-exports WebhookSender, EventType, etc.
│   ├── CLAUDE.md        # Notifications module navigation doc
│   ├── webhook.py       # Event types, config, filtering, async sender with retry
│   └── slack.py         # Slack Block Kit formatter
│
├── cloud/               # Cloud-only components (TASK-022+)
│   ├── __init__.py      # Re-exports 69 symbols (clients, provisioning, firewall, backup, deploy, journal, etc.)
│   ├── digitalocean.py  # DO REST API v2 client (Droplets, SSH Keys, Firewalls)
│   ├── create_reconcile.py # Look up and adopt a resource by name when a create call's outcome is unknown (1.0.14)
│   ├── provisioning.py  # Size tiers, regions, provision_droplet() orchestration (TASK-023)
│   ├── size_availability.py  # Size-in-region availability check (T16)
│   ├── firewall.py      # Firewall lifecycle, IP allowlisting (TASK-025)
│   ├── spaces.py        # DO Spaces client (S3-compatible via boto3)
│   ├── ssh.py           # SSH key management, TOFU known-hosts, exec/SFTP (TASK-024)
│   ├── ssh_streams.py   # Reads a command's stdout and stderr together
│   ├── server_setup.py  # SSH-based server setup orchestration (TASK-026)
│   ├── server_status.py # Server resource metrics + service status via SSH (TASK-104)
│   ├── domain.py        # DNS check, set_domain(), remove_domain() (TASK-027)
│   ├── backup.py        # SSH-based backup + rollback (TASK-035)
│   ├── destroy_guard.py # Mount checks before `deploy destroy` deletes server directories (BYOS)
│   ├── destroy_teardown.py # `deploy destroy` Docker teardown (BYOS) + check that nothing of the project is left
│   ├── destroy_leftovers.py # `deploy destroy` (BYOS): remove the backup timer, sudoers rules, compose helper, runner users and nft rules
│   ├── backup_destination.py # Where backups go (Spaces bucket/region from the server .env, checked) + the off-site line + secret NAMES for the manifest
│   ├── backup_restore.py # Copy helpers for backup/restore (WAL sidecars, fail-on-error, restore as service user)
│   ├── restore_source_locks.py # Every source's sync lock, held on the server while a restore runs
│   ├── restore_pipeline_state.py # Local restore's dlt state reset + the duplicate-rows warning every warehouse restore shows
│   ├── backup_restore_checks.py # Checks on an extracted backup before a restore changes anything (Metabase volume) + warning and refusal line format
│   ├── file_sync.py     # Project file sync: SFTP + rsync (TASK-028)
│   ├── empty_guard.py   # Refuse an empty-dir rsync --delete mirror (1.0.14)
│   ├── rsync_transport.py # rsync over ssh verifying the paramiko-pinned host key (1.0.14)
│   ├── deployer.py      # Push deployment workflow + deploy lock (TASK-030)
│   ├── service_guard.py # Server-side timer that starts dango-web if a backup/restore/push client dies
│   ├── deploy_journal.py # Append-only JSONL deployment history (P8-004)
│   ├── deploy_lock_cmds.py # Root-owned directory deploy lock: shell commands that never open or follow planted entries (1.0.14)
│   ├── deploy_pending.py # Root-owned marker: a push that copied files but did not finish building (1.0.14)
│   ├── backup_fd_copy.py # Descriptor-pinned, no-follow copies for the root scheduled backup (1.0.14)
│   ├── scheduled_backup.py  # Server-side scheduled backup (TASK-103)
│   ├── resize.py        # In-place resize (power off → resize → power on) (TASK-104)
│   ├── migrate.py       # Server migration (new droplet via Spaces) (TASK-105)
│   ├── upgrade.py       # Remote Dango version upgrade (TASK-106)
│   ├── runtime_ownership.py  # Root-owned /srv/dango + venv, trust probe, venv rebuild (1.0.14)
│   ├── venv_leftovers.py # Best-effort steps around the server venv: optional spaCy model, leftover moved-aside venvs (1.0.14)
│   ├── srv_preflight.py # BYOS: refuse a dango-owned or writable /srv, /srv/dango before any root setup step (1.0.14)
│   ├── server_python.py # Python 3.11+ for the server venv: host interpreter or pinned build (1.0.14)
│   ├── server_python_scripts.py # Shell text + pinned values for that interpreter (detect, check, install)
│   ├── compose_helper.py # Root-owned compose helper text + install scripts (1.0.14)
│   ├── compose_migrate.py # Switch Docker access from the docker group to the helper (migration, fallback, downgrade restore)
│   ├── compose_steps.py   # Shared steps of the switch (run a script as root, dango-web stop/start, Metabase rebuild, version record)
│   ├── compose_versions.py # Version checks + client/server notices for the switch
│   ├── compose_scripts.py # Shell scripts + constants for that switch (tagged `# step:XX`)
│   ├── runner_isolation.py # Plan + failure policy + marker record + setup/upgrade wiring for the restricted runner users
│   ├── runner_scripts.py  # Shell text: runner users (+ the shared check that an account is one setup created), dirs, sudoers, loopback nft, marker
│   ├── runner_access_scripts.py # Shell text: ownership check, quiesce (skips a runner account setup did not create), project deny/notebook ACLs (run as dango), verify
│   ├── runner_persistence.py # Shell text: deny cron/at for the runners, clear crontab/at/linger/user units, checks
│   ├── runner_procs.py    # Shell functions: a runner's processes, leaving out only another container's (fail-closed)
│   ├── runner_reapply.py  # Re-apply the permission steps after deploy, push and restore
│   ├── server_compose.py # Server render run by the helper (1.0.14)
│   ├── metabase_pin.py   # Root-owned SHA-256 pin for custom Metabase versions (1.0.14)
│   ├── metabase_volume.py # `remote reset-metabase`: remove the Metabase volume and prove it is gone
│   ├── pushed_requirements.py # Root installs requirements only from the pusher's local files (1.0.14)
│   └── _server_templates.py  # Config file templates (incl. build_caddyfile(), backup timer)
│
│   # Backwards-compatible shims (re-export from local/)
├── network.py           # → platform.local.network
├── watcher.py           # → platform.local.watcher
├── watcher_lifecycle.py # → platform.local.watcher_lifecycle
└── watcher_runner.py    # → platform.local.watcher_runner
```

## Files

| File | Purpose | Key Symbols |
|------|---------|-------------|
| `docker.py` | Docker Compose lifecycle + persisted project-identity (1.0.8-Q9) + collision guard (1.0.8-Q8) | `DockerManager`, `ServiceStatus`, `get_compose_project_name()`, `render_docker_compose()`, `_get_existing_container_working_dirs()`, `_legacy_path_hash()` |
| `compose_exec.py` | Dango-side compose wrapper. With the marker file (`/srv/dango/compose/active`, root-owned) compose runs through `sudo -n dango-compose <verb>` (caller timeouts raised above helper lock wait + budget; exit 75 -> `ComposeBusy`, 124/137/143 -> `TimeoutExpired`, signalled wrapper -> `ComposeInterrupted`); without it the legacy direct argv is unchanged. The marker is written by `cloud/compose_migrate.py` (setup, `remote upgrade`) | `uses_helper`, `run_compose`, `render`, `render_args`, `effective_timeout`, `ComposeBusy`, `ComposeInterrupted`, `ComposeRenderError` |
| `common/startup.py` | Shared startup helpers | `run_pending_migrations`, `ensure_dbt_schemas`, `check_duckdb_version_alignment`, `ensure_duckdb_driver`, `start_docker_services`, `setup_metabase_if_needed`, `metabase_startup_work_pending`, `wait_for_metabase_if_needed`, `apply_metabase_duckdb_lock_if_needed`, `import_dashboards` |
| `common/startup_prologue.py` | The local startup steps `serve` and `web` both run before serving: project `.env` load, DuckDB version alignment, log rotation, pending migrations, stale-lock cleanup, dbt schemas (optionally under `DbtLock`). Raises `PrologueError(label, cause)`; callers print and exit their own way. Docker, Metabase and driver download stay in the callers. `dango start` calls only `load_project_env(root, skip=LOCAL_START_RESERVED_ENV, skip_prefixes=LOCAL_START_RESERVED_PREFIXES)` (before anything is spawned; `DANGO_CLOUD_MODE`, `DANGO_PROJECT_ROOT` and `UVICORN_*` are never taken from `.env` there; a failed load leaves the environment unchanged). `load_project_env` reads through `utils/project_env.load_env` (and re-raises the original error); `serve`, `web` and `start` all turn a failed load into one message through `describe_env_load_error(exc, command)` (the wording lives in `utils/project_env.describe_env_read_error`) (`Cannot read <path>: <reason>` plus a hint; `serve` prints it plain to stderr and exits 1) | `run_local_prologue`, `load_project_env`, `LOCAL_START_RESERVED_ENV`, `LOCAL_START_RESERVED_PREFIXES`, `describe_env_load_error`, `PrologueError` |
| `common/metabase_setup_report.py` | The lines `dango start` prints when Metabase setup did not finish: each error item redacted, cut and Rich-escaped; the closing message follows `duckdb_connected` (not connected: setup did not finish and Metabase is not connected to the warehouse yet, nothing lost, running `dango start` again is safe and retries the setup). Returns lines, never prints; local `dango start` only (`serve` prints its own plain stderr warning) | `metabase_setup_failure_lines` |
| `common/printed_errors.py` | How the error items of a Metabase setup, save, load, provision or import result are printed: each item redacted (known project secrets, then patterns), DuckDB lock text rewritten, flattened to one line, cut at 500 characters and Rich-escaped last; at most 8 items, then "... and N more"; a plain-text variant (`rich=False`) for `serve`'s stderr warning. Callers: `cli/commands/metabase_cmd.py`, `dashboard.py`, the dashboard-import line of `platform.py` (`dango start`), `serve.py`, `common/metabase_setup_report.py`. Local code: runs on Windows, macOS and Linux | `error_items`, `bounded_error_text`, `printable_error_text`, `error_lines`, `MAX_ERROR_CHARS`, `MAX_ERROR_ITEMS` |
| `common/metabase_credential_state.py` | Read-only Metabase admin credential classification for `serve` (no repair; at most one health GET + one login) and the server-side repair command | `metabase_admin_credential_state`, `cloud_repair_admin_command` |
| `common/metabase_credential_migration.py` | Legacy Metabase credential state machine | `prepare_metabase_credential_migration`, `migration_pending`, `complete_metabase_credential_migration` |
| `common/metabase_admin_repair.py` | Automatic data-preserving recovery of a lost Metabase admin credential (offline `reset-password` CLI, never deletes the volume) | `repair_admin_credential`, `describe_repair_outcome` |
| `local/network.py` | Shared nginx routing (local dev) | `NetworkConfig`, `NginxManager`, `HostsManager` |
| `local/routing.py` | Read-only `routing.json` access (same file as `NetworkConfig.routing_file`); used by auth-disabled mode | `routing_file_path()`, `get_registered_domains()` |
| `local/watcher.py` | File change detection; whether a file belongs to the watched patterns is decided by `ingestion/file_listing.matches_pattern()` (the loader's reading: a pattern with no folder part is a file name matched at any depth; with a folder part or `**` it is read from the watched folder or from any folder below it, since a source's folder sits below the watched `data/uploads`; `**` is any number of folders); a move counts for both its source and its destination name, so a file saved by renaming a temporary copy over it (`utils/atomic_files.py`) still triggers; for the user's data directories (`watch_directory(..., data_files=True)`, used by `watcher_runner` target `file_sync`) a dot-prefixed folder counts as hidden only below the watched directory, so a project under `~/.work` is still watched; every other target (dbt models, the `.dango` `sources.yml` watch) keeps the old rule, so the `sources.yml` watch stays inactive; Excel lock files (`~$name.csv`) never trigger | `DebouncedFileHandler`, `FileWatcher`, `MultiTargetWatcher`, `SyncTrigger` |
| `local/watcher_lifecycle.py` | Watcher subprocess lifecycle. `kill_orphan_watchers` matches only the command line `[python, .../watcher_runner.py, <absolute project directory>]` whose directory resolves to exactly this project (never a substring or relative path) | `start_file_watcher`, `stop_file_watcher`, `get_watcher_status`, `get_watcher_pid_file_path` |
| `local/watcher_runner.py` | Background watcher process. `SyncWithRerun` runs the file-change sync (all sources); the sources it was refused because a sync of them was already running (`source_lock.ALREADY_RUNNING_PHRASE`, names read from the printed reason) are waited for by a timer that looks every 15 s, and each is synced alone, once, when its lock is free (`dango sync <name>`), never the other sources; the next full sync replaces the waiting list; each step prints a `[FileWatcher]` line. Its output (`.dango/watcher.log`) is masked as written (`utils/log_redaction.redact_standard_streams`), and a failed command's stderr is masked before the 500-character cut. A sync it starts that runs past `SYNC_LIMIT_SECONDS` is stopped with everything it started (`sync_stop`), through `sync_stop.run_with_limit` (a command that exited is judged by its exit; output reads are bounded) | `main`, `SyncWithRerun` |
| `scheduling/scheduler.py` | APScheduler wrapper with SQLite persistence, event listeners, retry callback | `SchedulerService` |
| `scheduling/resilience.py` | Resilience: retry with backoff, timeout via thread kill (not for sync jobs: `inject_timeout=False`), cancellation | `ResilienceConfig`, `run_with_resilience`, `_execute_with_timeout`, `_raise_in_thread` |
| `scheduling/history.py` | Execution history tracking for scheduled jobs | `record_start`, `record_completion`, `record_failure`, `get_schedule_history`, `get_recent_history`, `get_average_duration`, `get_last_run`, `cleanup_old_records` |
| `scheduling/jobs.py` | Module-level job functions (pickle-safe) | `configure_jobs`, `run_scheduled_sync`, `run_scheduled_dbt`, `run_scheduled_script` |
| `scheduling/sync_trigger.py` | Subprocess entrypoint for sync operations (progress writing, lock, OAuth) | `run_manual_sync()`, `_write_status()` |
| `sync_process.py` | Subprocess launch + polling for process-isolated syncs. Like every Python child Dango starts (web server, watcher, Marimo), the sync gets `utils/stdio.utf8_stdio_env()` so its log file is UTF-8 on any locale | `launch_sync_subprocess`, `poll_sync_status`, `poll_sync_status_blocking`, `read_sync_status`, `cleanup_sync_status`, `clean_dead_status_files` (run when the status watcher starts: removes status files of dead sync processes), `start_sync_status_watcher`. The status file carries the sync's `record_id`; when the process dies without a terminal status, the pollers close that execution row (`scheduling/history_close.py`) |
| `sync_stop.py` | Ends a sync subprocess before the caller moves on: one SIGTERM (`request_stop`, also used by both pollers at a starter's time limit; a second signal would interrupt dlt while it finishes running load jobs), `SIGKILL` after `STOP_GRACE_SECONDS`, then the descendants seen while it ran. A sync that already reported failure gets `SELF_EXIT_SECONDS` to exit first. Windows `terminate()` ends it at once. Afterwards starts Metabase if that process had stopped it (marker `.dango/state/metabase_stopped_<pid>`, written by `metabase_lifecycle`). `scheduling/jobs.py` calls it for every scheduled source sync that did not complete, `sync_deadline.finish_timed_out()` for a sync past its limit, and the watcher with no sync id. `run_with_limit()` runs the watcher's `dango sync` under its limit with this stop; a command that has exited is judged by its exit, and every read of its output is bounded | `request_stop`, `stop_sync_process`, `run_with_limit` |
| `sync_deadline.py` | A sync has no time limit inside its own process. The process that starts one enforces it: a schedule its `timeout_minutes` (default `DEFAULT_SCHEDULE_LIMIT_MINUTES`), the web server `WEB_SYNC_LIMIT_MINUTES` (Sources page, `/api/sync/trigger`, the first sync after deploy), the file watcher `WATCHER_SYNC_LIMIT_MINUTES`. At the limit the poller sends one stop signal and returns `timed_out`; the starter then calls `finish_timed_out()` (web: `finish_if_timed_out()`), which stops the process and everything it started (`sync_stop`), then writes a failed history entry per source unless the sync recorded one itself, closes the execution row and logs one activity line. The watcher stops its `dango sync` the same way, without a sync id. A sync started over SSH (`dango remote sync`, MCP `remote_sync`) is limited on the server: `server_limit_prefix()` puts coreutils `timeout` right before the sync, which stops its whole process group at `SERVER_SYNC_LIMIT_MINUTES` and kills it after the stop grace (exit 124 = stopped at the limit, `server_limit_message()`; exit 137 = killed, outcome unknown, `server_killed_hint()`). A sync run in a terminal (`dango sync`) or by MCP `run_sync` (in the MCP process, on a worker thread) has no limit. A row closed by `record_stopped_sync` keeps a success the sync recorded itself (`history_close.record_failure_unless_succeeded`). Local code: runs on Windows, macOS and Linux | `finish_timed_out`, `finish_if_timed_out`, `run_web_sync` (one source in a sync subprocess under the web limit; used by the first sync after deploy), `record_stopped_sync`, `schedule_limit_message`, `web_limit_message`, `watcher_limit_message` |
| `notifications/webhook.py` | Event types, config models, event filtering, async sender with retry | `WebhookSender`, `WebhookConfig`, `NotificationConfig`, `EventType`, `EventCategory`, `WebhookPayload` |
| `notifications/slack.py` | Slack Block Kit formatter for webhook payloads | `format_slack_message` |
| `cloud/digitalocean.py` | DigitalOcean REST API v2 client | `DigitalOceanClient` |
| `cloud/create_reconcile.py` | Create POSTs (droplet, firewall, SSH key) are sent once; after a 5xx, timeout or dropped answer the resource is found by its unique name and adopted when exactly one matches (none or several: `CloudError`). 429 and connection failures before sending are still retried | `reconcile_create`, `CreateOutcomeUnknown`, `list_firewalls`, `same_public_key` |
| `cloud/provisioning.py` | Droplet size tiers, regions, provisioning orchestration | `DropletSizeTier`, `RegionInfo`, `SIZE_TIERS`, `DEFAULT_TIER`, `provision_droplet`, `wait_for_droplet_ready`, `wait_for_ssh`, `suggest_nearest_region`, `save_provisioning_metadata` |
| `cloud/size_availability.py` | Which DO regions offer a droplet size (wizard region filter + pre-provision check, T16) | `regions_for_size`, `offerable_regions`, `fetch_sizes`, `check_size_in_region`, `SizeUnavailableError` |
| `cloud/firewall.py` | Firewall lifecycle and IP allowlisting | `create_default_firewall`, `add_allowed_ip`, `restrict_web_to_ips`, `allow_all_web`, `validate_ip_or_cidr`, `save_firewall_metadata` |
| `cloud/spaces.py` | DigitalOcean Spaces (S3-compatible) client | `SpacesClient` |
| `cloud/ssh.py` | SSH key management (runs on the user's computer, Windows included; a non-empty private key is copied to `backups/ssh-keys/` before `generate_key_pair()` replaces it), TOFU known-hosts, command exec, SFTP | `SSHManager`, `CommandResult` |
| `cloud/ssh_streams.py` | Reads a command's stdout and stderr together (stderr in a thread): both share one SSH window, so leaving one unread stalls the command. The command timeout limits silence on stdout, so every long server command (backup copy and archive, restore extraction, copy and Metabase copy, the client's Spaces restore) is wrapped in `keepalive`, which prints a blank line every `KEEPALIVE_SECONDS` (30) while it runs: the timeout then measures a lost connection, not a large copy | `read_streams`, `keepalive`, `KEEPALIVE_SECONDS` |
| `cloud/server_setup.py` | SSH-based server setup orchestration (16 steps + optional UFW for BYOS) + install source detection | `setup_server` (`setup_ufw`, `install_source` params), `SetupResult`, `resolve_install_source` |
| `cloud/server_status.py` | Server resource metrics, service status, PyPI version check | `ServerStatus`, `ServiceInfo`, `collect_server_status`, `check_latest_pypi_version`, `get_local_resource_usage` |
| `cloud/domain.py` | DNS check, domain set/remove for HTTPS via Caddy | `check_dns`, `set_domain`, `remove_domain` |
| `cloud/backup.py` | SSH-based backup and rollback (private staging; only regular files/dirs copied; every restore copy command holds a shared `flock` on staging (`exec 9<staging && flock -s 9`, with or without the sync-lock holder); a restore's cleanup leaves staging and its kept directory in place while a copy still holds it (`_remove_leftovers(busy=)`), and when the failing step did not answer (timeout, lost connection, Ctrl-C) the client waits for that lock (`_wait_for_copy`, re-arming the restart guard every `COPY_WAIT_SECONDS`) before it re-applies permissions and starts the services; a wait cut short (a second Ctrl-C, a lost connection) leaves the site stopped for the restart guard, and `RestoreFailedError` says so, promises the guard's start only while the guard is armed (`ServiceGuard.armed`), and names `dango remote repair`, which refuses while the copy runs; Metabase YAML errors name the line and column only, never PyYAML's text, which quotes the line (it can hold the admin password); restores remove live WAL sidecars of `DATABASE_FILES` first and never turn auth off; a failed copy fails the step). Every project path is in `BACKUP_FILES`/`BACKUP_DIRS`/`SECRET_FILES` or `EXCLUDED_PATHS` (test-enforced) | `create_backup`, `rollback`, `wal_sidecar_names`, `list_local_backups`, `rotate_local_backups`, `BackupManifest`, `BackupResult`, `RestoreResult`, `BACKUP_FILES`, `BACKUP_DIRS`, `DATABASE_FILES`, `EXCLUDED_PATHS`, `SECRET_FILES`, `get_remote_compose_project_name()` |
| `cloud/backup.py` root compose calls | With the helper marker, `stop_services`/`start_services`/volume lookup and the callers in `remote_repair.py` (`start`), `metabase_volume.py` (`down-volumes`, `volume-path`) and `deploy destroy` (`destroy_teardown.py`) use `server_compose_cmd(...)` (helper verb, else the legacy command; destroy's legacy command does not mask failures); the timer's `scheduled_backup.py` checks the marker in Python (`uses_helper`) and runs the helper directly. Backup order with the helper: `stop metabase` (busy = abort, nothing stopped), `systemctl stop dango-web`, `stop metabase` again; a busy `start` still starts dango-web and is reported. Timeouts = `root_helper_timeout(verb)` | `DockerBusyError`, `root_helper_timeout`, `DOCKER_BUSY_MESSAGE` |
| `cloud/metabase_volume.py` | `remote reset-metabase`'s removal step. Neither exit status proves a removal (`docker compose down --volumes` exits 0 when it keeps a volume another container uses; the legacy command ends in `\|\| true`), so only a `docker volume inspect` (helper: `volume-path`) answering "no such volume" lets the caller delete saved files. The volume looked for is named from the server's validated project id | `remove_metabase_volume` |
| `cloud/backup_destination.py` | The Spaces destination the server-side backup uses (`SPACES_BUCKET` / `SPACES_REGION` in the server `.env`, `cloud.yml` as fallback; both checked by `valid_bucket` / `valid_region` because root reads a file the service user writes), the `Off-site: yes/NO` line (`offsite_line`), and the NAMES (never values) of `.env` variables and `secrets.toml` keys that every backup manifest lists (`secret_names`, `secrets_included`); a quoted multi-line `.env` value is passed over whole. `archive_secrets_info` reads them back for `download` / `restore`; `.dango/cloud.yml` (`CLOUD_CONFIG_FILE`) is never backed up | `validated_destination`, `destination_from_env`, `load_cloud_yml` (the server cloud.yml read as data: links and FIFOs read as absent, YAML errors carry no file text), `server_reads_destination`, `offsite_line`, `env_secret_names`, `toml_secret_names`, `server_secret_names`, `local_secret_names`, `archive_secrets_info`, `reenter_message`, `secrets_marker_line`, `OFFSITE_PREFIX`, `RESTORE_SECRETS_PREFIX`, `CLOUD_CONFIG_FILE` |
| `cloud/backup_restore.py` | Shell copy helpers shared by `backup.py` and `scheduled_backup.py`; restores run as root but write project files as the service user (`runuser -u dango --`), and root writes only the Metabase volume (refusing symlinked destinations). `restore_file_cmd` copies to `<dest>.restore-tmp` and renames it into place (a symlinked dest is followed and kept, a directory there fails; `before_rename` steps run after a whole copy, `undo` steps when they or the rename fail), so a full disk never leaves a database half-written; the databases (`DATABASE_FILES`) are restored that way first, their WAL cleared just before the rename and their staged copy removed so the `data/` merge does not copy the warehouse again in place. `BACKUP_EXCLUDES` leaves out `*.restore-tmp` | `wal_sidecar_names`, `restore_file_cmd`, `restore_dir_cmd`, `restore_backup_dir_cmd` (notebooks are replaced, not merged: the old directory is renamed aside into a private `dango-restore-kept-*` directory, put back if the copy fails), `private_dir_cmd` (root-only restore staging/upload under `/srv/dango/.restore`), `restore_volume_file_cmd` (Metabase H2 files: copied to `<name>.restore-tmp`, given the old file's owner and mode, else the volume's owner, and renamed into place; a directory there is refused), `hand_staging_to_service_user_cmd`, `AS_SERVICE_USER`, `backup_file_cmd`, `backup_dir_cmd`, `prune_backup_staging_cmd`, `BACKUP_EXCLUDES`, `auth_config_keeps_auth_on` |
| `cloud/restore_pipeline_state.py` | dlt local pipeline state at restore time. `set_aside_pipeline_state()` moves `<name>` aside in the project's `.dlt/pipelines` (its `extra_root`) and, only when `DLT_DATA_DIR` is set, in `$DLT_DATA_DIR/pipelines`; dlt's machine-wide folder (1.0.14's) is never touched otherwise. A folder under a root outside the project (an operator's `DLT_DATA_DIR` shared by several projects) is moved only when `pipeline_home.owns_pipeline_dir()` proves it is this project's; another project's stays (`kept_foreign`, printed as a note by the local restore). Dango does **not** rebuild it from the warehouse (it calls dlt's extract/normalize/load, not `run()`), so after it is moved aside, lost or deleted an incremental source starts over and append-type tables can get duplicate rows. A known limitation, shown rather than fixed: every restore that brings back the warehouse (`dango backup restore`, `restore_from_archive`, `restore_from_spaces`) shows `DUPLICATE_ROWS_WARNING`; a server restore returns it when it completes, and puts it in its error (`backup.RestoreFailedError`, which also names the safety backup and `dango remote rollback --backup <path>`) when it fails after it began writing project files. A new warehouse-restoring path must show it too, and must not leave the old state beside a replaced warehouse when a later step fails (local: the state is moved before the warehouse is renamed, and an unfinished-restore marker, `utils/restore_marker.py`, covers a kill; server: the shell step that moves it runs in the warehouse's `before_rename`, right before the rename, tests nothing about staging (a client that stopped waiting may have cleaned up), and is undone when the copy or rename fails, so a full disk on the warehouse copy leaves both as they were; `RestoreFailedError` carries the warning once that step was passed, and whenever the failing step did not answer (timeout, lost connection, Ctrl-C), since its command may still be running). The server's unfinished-restore marker (N5): `restore_marker_cmd()` writes `.dango/state/restore_incomplete.json` (`"server": true`, the archive and safety backup) as the service user, atomically, after the services stop and before the first project file changes (both `restore_from_archive` and `scheduled_backup._restore_from_spaces`; a failure stops the restore with nothing changed); A restore that finds an earlier unfinished restore's marker (`read_marker_cmd()`/`parse_marker_answer()`) keeps naming that marker's safety backup (`rollback_target()`, only a `restore_marker.backup_path_ok()` path; any other value names this run's), from before the first unfinished restore, in the new marker and its errors (this run's own is recorded as `safety_latest`: it holds the half-restored state); a marker that cannot be written stops the restore with `marker_write_failed()` (nothing changed). `clear_restore_marker_cmd()` removes it after the last step (a failure is a warning, `marker_left_warning()`). A restore that dies or fails between them leaves it, so every server sync is refused (`utils/restore_marker.py`), `RestoreFailedError(syncs_refused=True)` and a guard stop after the first copy say so (`SYNCS_REFUSED_NOTE`), and `server_restore_notice()` shows it in `dango remote status` | `restore_marker_cmd`, `clear_restore_marker_cmd`, `read_marker_cmd`, `parse_marker_answer`, `earlier_marker`, `rollback_target`, `marker_write_failed`, `SYNCS_REFUSED_NOTE`, `marker_left_warning`, `server_restore_notice`, `pipeline_names`, `set_aside_pipeline_state`, `set_aside_pipeline_state_cmd`, `put_back_pipeline_state_cmd`, `pipeline_state_moved_cmd`, `DUPLICATE_ROWS_WARNING` |
| `cloud/restore_source_locks.py` | A server restore and a sync on the server never run at once. Both restore paths take every source's sync lock (`every_source_sync_lock`) before anything is stopped or changed (over SSH after the archive is checked, before the safety backup; a Spaces restore before it downloads), refuse naming the source and the server process if one is held, and let go after the project is written, before services start. A holder process runs as the service user (so root makes no lock file or folder) and keeps the locks until its stdin closes: at the end, or when the SSH connection drops (its 30 s "alive" line is what lets sshd notice a silently lost client, which can take many minutes). Over SSH, root's copy commands hold a shared `flock` on the restore's staging directory (they take it themselves, so also when there is no holder), which the holder waits for, so a copy still running keeps the locks. Only a held lock refuses: a server whose Dango has no sync locks, or a holder that cannot run, restores with a warning. A Spaces restore runs the server's own code (`restore_from_spaces`), so it checks only once the server has this version. A new restore path must take these locks too. A sync between sources or in its follow-up work holds no source lock. `HOLDER_SCRIPT` runs on the server only; the module itself is imported on Windows | `hold_over_ssh`, `hold_on_server`, `ServerSyncLocks`, `HOLDER_SCRIPT`, `UNSUPPORTED_WARNING`, `UNCHECKED_WARNING` |
| `cloud/restore_rename.py` | The server `python3` command a restore uses to move a directory by `rename(2)` only (never `mv`, which copies and deletes on `EXDEV`); the move aside is also refused when `/proc/self/mountinfo` lists a mount inside the directory, or cannot be read. The undo moves are not checked. Also the check every cleanup of a restore leftover or backup staging directory makes before deleting: kept, with a warning, when a mount is at or below it or the table cannot be read or parsed (`backup._sweep_stale_leftovers`, `backup._remove_leftovers`, `scheduled_backup._remove_leftover_dir`). Both server programs are built from the source of `mount_points` / `kept_reason`: keep those self-contained, valid on Python 3.10, and free of a literal pair of braces (`find -exec` would replace it). A new deletion of such a directory must go through one of those helpers. `deploy destroy` uses the same check (`cloud/destroy_guard.py`); the kept reason names the mount points | `RENAME_COMMAND`, `leftover_check_cmd`, `kept_reason`, `mount_points`, `MOUNT_TABLE`, `KEPT_MARKER`, `SAME_FILESYSTEM_ERROR` |
| `cloud/destroy_guard.py` | The mount checks `deploy destroy` (BYOS) makes before its two recursive deletes on the server: `rm -rf /srv/dango` and `userdel -r dango` (the home comes from the server's user database). Fails closed: a mount at or below, an unusable mount table or a check that cannot run refuses the delete | `mount_refusals`, `server_root_refusal`, `home_refusal`, `REMOVE_SERVER_ROOT_CMD`, `REMOVE_USER_CMD` |
| `cloud/destroy_teardown.py` | The Docker teardown of `deploy destroy` (BYOS). Compose (helper `destroy`, else `down --volumes --rmi local`) runs only when `docker` and the files it needs are on the server (the helper exits 64 without them, as after an interrupted removal of `/srv/dango`). Unfinished when it fails, when the listing cannot run, or when a container or volume with the project's Compose label is left (`down` exits 0 with a volume still in use). The listing looks under the helper's pinned name, the server project.yml name, the local project's name and the `/srv/dango/project` path hash; Compose runs only under the name the server uses. Without `docker`, volume directories under `/var/lib/docker/volumes` are looked for (a custom Docker data directory is not seen). Nothing but the Compose command removes anything | `run_teardown`, `Teardown` |
| `cloud/destroy_leftovers.py` | The root script `deploy destroy` (BYOS) runs after the Docker teardown and the deletes of `/srv/dango` and the `dango` user (so a refused delete leaves it for the retry). Order: disable the `dango-backup` timer and stop its service without waiting; delete `dango-run`/`dango-nb` (only an account setup created, `runner_scripts.runner_account_check`: in `/etc/passwd`, Dango's home, `nologin`; any other is kept, not signalled, and the script prints `<user> was not created by Dango and was kept`, which destroy shows as a note), first removing the `user@<uid>.service` mask on its uid and killing its processes through `runner_procs`; then the runner nftables table and unit; then the files (backup units, both sudoers rules, the compose helper and its lock directory, the nft rules file). Idempotent; exit 1 at the first failed removal stops the destroy (local config kept). Left on purpose: logrotate and journald config, `/opt/dango/python`, server-wide SSH/firewall hardening, and the name-keyed deny entries (sshd `DenyUsers` drop-in, `cron.deny`/`at.deny`, the `dango-nb` deny ACL on a `data` link target) | `REMOVE_LEFTOVERS_CMD`, `remove_leftovers_cmd`, `FILES`, `USERS` |
| `cloud/runner_procs.py` | Shell functions `runner_pids`/`kill_runner` used by destroy and by quiesce (setup, `remote upgrade`, re-apply, `isolation disable`): every process of the user (`pgrep -u`) except one that is provably another container's: in this shell's user namespace and either in another PID namespace (a Docker container) or under another root directory (a `--pid=host` container); such a process is neither killed nor waited for. Fail-closed: a process whose namespace links or root cannot be read counts, and so does every process when this shell's own links cannot be read. A runner can get its own PID namespace or root only inside a user namespace of its own, which always counts. Signals with procps `kill` (`env kill`), not the builtin | `functions`, `PROC`, `KILL` |
| `cloud/backup_restore_checks.py` | Refuses, before anything changes, a backup that holds Metabase data when the server has no Metabase volume (`restore_from_archive(require_metabase_volume=False)` for a migration onto a fresh server keeps a warning instead). `spaces_restore_script` is what the CLI runs on the server for a Spaces restore: `RESTORE_WARNING_PREFIX` / `RESTORE_ERROR_PREFIX` mark the one-line warnings and the one-line refusal it prints. The archive's `manifest.json` is deliberately not enforced: an SSH-made manifest is built from newline-split listings a notebook user can influence | `staged_h2_command`, `has_local_h2`, `spaces_restore_script`, `METABASE_VOLUME_MISSING`, `RESTORE_WARNING_PREFIX`, `RESTORE_ERROR_PREFIX` |
| `cloud/file_sync.py` | Project file sync with change detection (hash keys use `/` on every platform, like the server's); project writes run as `dango` via `project_files`, rsync's server side runs as `dango`, and an empty local sync dir over a non-empty server copy is refused unless `allow_empty` | `sync_project_files`, `SyncResult` |
| `cloud/empty_guard.py` | Refuse `rsync --delete` of an empty local directory over a non-empty server copy | `refuse_empty_mirrors` |
| `cloud/rsync_transport.py` | rsync with `StrictHostKeyChecking=yes` against SSHManager's known_hosts + port; refuses unpinned hosts; sends a mode-normalised copy (dirs 0755, files 0644/0755), never the project's own modes; `require_push_supported()` refuses `deploy` and `remote push` on native Windows (no rsync) before anything is created, pointing to WSL | `rsync_target`, `_rsync_directory`, `require_push_supported`, `native_windows` |
| `cloud/deployer.py` | Push deployment workflow with deploy lock. The lock records the holder's process id, process start time and a hash of its computer (`client_pid`, `client_started`, `client_host`): a lock from this same user and computer whose process has ended is taken over without `--force` (with a warning), unless a Dango step is still running on the server outside dango-web; a running one, another computer's, or one without that record (older client) is refused with `DeployLockHeldError`, which the CLI and MCP report without the rollback hint | `push_deploy`, `DeployLock`, `DeployLockHeldError`, `DeployResult` |
| `cloud/service_guard.py` | Restart guard for the client-driven steps that stop the site: `create_backup` (only with `restart_services=True`), `restore_from_archive`/`rollback` and `push_deploy` arm a transient systemd timer before the first stop, and disarm it right after their own start. If the client dies, the timer fires after `GUARD_WINDOW` (10 min), waits while any process matches `BUSY_PATTERN` (every Dango server command names `/srv/dango`, a backup/restore staging directory or the compose helper) plus a quiet minute; a restore's sync-lock holder (command line holds `DANGO-LOCKS`) does not count, since it only waits and lives as long as a paused client's connection, but a copy it waits for does, at most 2 h; then it waits, without a limit, until no restore copy holds its lock on a staging directory (`copy_wait_cmd(STAGING_PATTERN)`; `STAGING_PATTERN` must match `backup.RESTORE_STAGING_PREFIX` under `RESTORE_STAGING_ROOT`, test-enforced; `dango remote repair` checks the same locks without waiting, `restore_copy_refusal` / `copy_busy_cmd`), writes `/run/dango-service-guard-fired-<run id>` and starts dango-web. Every progress event before `start_services` is a checkpoint (`ServiceGuard.watch` / `checkpoint`): re-arm if due (at most once a minute by either the monotonic or the wall clock, since the monotonic clock may not count a laptop's sleep; the new unit is armed before the old one is stopped, and a failed re-arm also stops the old unit), then check for the run's marker. A paused client that wakes after the guard fired raises `ServiceGuardFiredError` before its next step; restore's file copy and Metabase copy and push's `dbt run` check for the marker inside their own server command (`ServiceGuard.guarded`, answer read by `fired_in`), so no sleep between a check and that change can slip through; `create_backup` deletes an archive finished after the guard fired. A restore stopped this way names its safety backup and the `dango remote rollback --backup <path>` command (plain `rollback` never picks a safety backup), and after its file copy says it may be only partly applied. Arming clears any earlier run's guard. Separate unit names from `upgrade_guard.py`. Failures are warnings naming `dango remote repair`. `remote status` reads `guard_pending`; the dead-push lock takeover in `deployer.py` asks `step_running_outside_web` (a `BUSY_PATTERN` process outside dango-web's cgroup) | `ServiceGuard`, `ServiceGuardFiredError`, `fired_in`, `guard_pending`, `step_running_outside_web`, `guard_script`, `copy_wait_cmd`, `copy_busy_cmd`, `restore_copy_refusal`, `COPY_BUSY_EXIT`, `STAGING_PATTERN`, `ServiceGuard.armed`, `fired_path`, `BUSY_PATTERN`, `GUARD_WINDOW` |
| `cloud/deploy_journal.py` | Append-only JSONL deployment history | `DeploymentRecord`, `write_local_journal`, `write_remote_journal`, `read_local_journal`, `read_remote_journal`, `get_latest_deployment` |
| `cloud/deploy_lock_cmds.py` | Shell commands for `/srv/dango/deploy.lock`, a root-owned directory (made with `mkdir`) holding `lock.json`; an entry at the path that is not such a directory counts as a held lock | `read_cmd`, `create_cmd`, `remove_cmd`, `remove_if_ours_cmd` |
| `cloud/deploy_pending.py` | Root-owned `/srv/dango/.deploy-build-pending` marker: set before a push copies files, cleared when the build succeeds; the next push then runs `dbt deps` and a full `dbt run` | `build_pending`, `mark_build_pending`, `clear_build_pending` |
| `cloud/backup_fd_copy.py` | Copies project files and directories for the scheduled backup through descriptors opened with `O_NOFOLLOW` (no pathname is reopened) | `open_dir_beneath`, `open_owned_dir`, `copy_file_beneath`, `copy_tree_pinned` |
| `cloud/scheduled_backup.py` | Server-side scheduled backup to Spaces; the health file and first-run marker are written to a temporary file and renamed (`_replace_file`, mode 0644), so a full disk or kill leaves the previous file whole (nothing reads the marker's content); `_load_spaces_config` reads the destination from the server `.env` first; `ScheduledBackupResult.off_site` is true only after the upload size was confirmed; `main()` prints the off-site line | `run_scheduled_backup`, `main`, `list_spaces_backups`, `restore_from_spaces` (its extraction, copies and ownership fix run without a time limit, `_run_local(timeout=None)`; the Metabase H2 copy uses `restore_volume_file_cmd`), `enable_scheduled_backup`, `disable_scheduled_backup` |
| `cloud/resize.py` | In-place droplet resize (power off → resize → power on, regenerate dbt profiles) | `resize_droplet`, `ResizeResult`, `validate_size_slug`, `generate_dbt_profiles_yml`, `regenerate_dbt_profiles`, `get_disk_warning`, `get_power_state`, `power_on_and_wait` |
| `cloud/migrate.py` | Server migration via Spaces (new droplet, transfer data, destroy old). Not reachable from the CLI in 1.0.14 (`remote migrate` is switched off); tested by calling the function directly | `migrate_server`, `MigrateResult` |
| `cloud/upgrade.py` | Remote Dango version upgrade (pip install, migrations, Docker rebuild) | `upgrade_dango`, `UpgradeResult`, `validate_version_string`, `check_versions` |
| `cloud/upgrade_guard.py` | Server-side systemd timer that starts `dango-web` if the upgrading client dies (re-armed per step, waits while a step runs) | `UpgradeGuard` |
| `cloud/upgrade_preflight.py` | Checks `upgrade_dango` makes before it stops or changes anything: a custom Metabase `MB_VERSION` without an administrator pin (`compose/metabase-jar.pin`) is refused with the full pin command (`DANGO-D025`); uses the server's own parsers (`mb_version_of`, `parse_pin_record`) and a link-safe direct write for servers whose helper cannot pin yet | `check_metabase_pin`, `recovery`, `direct_pin_script` |
| `cloud/upgrade_access.py` | `upgrade_dango` at the target version: finish the compose-helper switch (or an interrupted downgrade's restore) | `switch_at_target` |
| `cloud/isolation_downgrade.py` | A downgrade below 1.0.14 removes the runner-isolation marker (nothing else) and says isolation is not enforced; `remote status` also reads the installed version (`unsupported` state) | `demote`, `not_enforced_line` |
| `cloud/compose_helper.py` | Root-owned compose helper (POSIX sh text, sudoers rule, install scripts, per-verb budgets, `server_compose_cmd`) | `helper_script`, `install_script`, `server_compose_cmd`, `VERB_BUDGET`, `min_caller_timeout` |
| `cloud/compose_migrate.py` (+ `compose_steps.py`) | Switch to the helper: install + self-test, pin + render, marker last, remove the `docker` group, end processes that hold the gid (T), fallback to the group with a warning (only when the marker did not exist before the command; otherwise the switch is kept), downgrade restore (group back, Metabase volume to uid 999), first-deploy build, version record + client notices | `migrate_docker_access`, `enable_fresh`, `prebuild_images`, `restore_docker_access`, `enter_fallback`, `needs_migration`, `rebuild_command`, `refresh_web_unit`, `ownership_steps`, `client_version_notice` |
| `cloud/compose_scripts.py` | Shell scripts for the switch (prechecks, self-test, render/verify, consistency check, group removal, process drop, fallback, downgrade restore, marker + version record, ownership step) | `marker_script`, `terminate_script`, `restore_script`, `ownership_steps`, `release_of` |
| `cloud/runner_isolation.py` (+ `runner_scripts.py`, `runner_access_scripts.py`) | Inert builders for the restricted runner users: ordered step list (marker last, fatal vs warn policy), id rules, marker record read, root scripts (users: the subordinate uid/gid ranges `useradd` gives a runner, or it already has, removed in the same step (lines keyed by name through `usermod`, by uid number by a rewrite under shadow's `<file>.lock`), an existing runner-named account setup did not create (`runner_account_check`: in `/etc/passwd`, Dango's home, `nologin`) refused with exit 5; dirs, sudoers, nft, marker) and service-user scripts (project deny ACLs, notebook ACL on `notebooks/`, its subdirectories and `.py` files, a read-only report of unreadable runner-made directories the ACL pass skipped, verify). `enable`/`enable_in_upgrade` run the plan in server setup and `remote upgrade` (ownership check first, no runner process while permissions are written); `runner_reapply` repeats the permission steps after deploy, push and restore | `build_steps`, `enable`, `reapply`, `run_steps`, `read_record`, `assert_runner_ids`, `as_service_user`, `project_permission_script`, `notebooks_acl_script`, `notebooks_report_script`, `verify_script` |
| `cloud/server_compose.py` | Server-side compose/Dockerfile render and bounded plugin-jar staging, run by the helper's `render` verb | `main`, `Layout`, `acquire_lock`, `quote_name` |
| `cloud/metabase_pin.py` | Which SHA-256 the server build accepts for the Metabase jar: compiled default for the default version, else a root-owned `compose/metabase-jar.pin` written by the helper's root-only `pin-metabase VERSION SHA256` verb (missing/mismatched/unsafe pin = render exit 68, build files untouched) | `digest_for_version`, `pin_custom`, `PinError`, `DEFAULT_MB_VERSION`, `DEFAULT_MB_DIGEST` |
| `cloud/upgrade_caddy.py` | Caddyfile WebSocket-route migration run by `upgrade_dango` | `run_ws_migration`, `has_ws_auth_endpoint` |
| `cloud/runtime_ownership.py` | Root-owned runtime: composable ownership steps (`OwnershipStep`) + verify script, root installs of pushed requirements only (`check_requirements`), in-place rebuild of a venv a non-root user could write (fails closed: `VenvRebuildError` aborts upgrade/setup) | `ownership_steps`, `build_ownership_script`, `build_verify_script`, `apply_ownership`, `secure_runtime`, `rebuild_untrusted_venv`, `at_target_restart_plan`, `venv_trust_findings`, `VenvRebuildError`, `ROOT_PYTHON` |
| `cloud/venv_leftovers.py` | Steps around the server venv that never abort a deploy or upgrade: the optional spaCy model (a timeout or failure is a warning naming the retry command; the download runs under a server-side `timeout` shorter than the SSH timeout) and a read-only warning, at the start of `upgrade_dango`, about `venv.untrusted-*` leftovers of an interrupted rebuild (names printed without control characters, markup escaped; the exact `rm -rf` per Dango-made name for an operator to run as root; Dango never deletes them) | `install_spacy_model`, `warn_stale_venvs` |
| `cloud/srv_preflight.py` | First step of a BYOS setup: `/srv` and `/srv/dango` must be absent or real root-owned directories closed to group/other write, with no ACL (`ls -ld` `+`) and no link, else setup stops before any root step, naming the unsafe path (advice: `dango remote upgrade` for an existing server, a fresh host, or move `/srv/dango` aside; never a non-recursive chown); after the script passes on an existing `/srv/dango`, the product's `venv_trust_findings` must be clean too (a dango-owned venv under a root-owned `/srv/dango` is refused); a check that cannot run also stops | `check_srv_dango`, `preflight_script`, `EXIT_UNSAFE` |
| `cloud/server_python.py` (+ `server_python_scripts.py`) | Interpreter for the server venv (Python 3.11-3.13, `requires-python`): a root-owned host interpreter under `/usr` (judged by owner/mode of every path component before it is run), else the pinned CPython build installed under `/opt/dango/python` (HTTPS download, size + SHA-256 checked before extraction, archive entries restricted, root-owned tree, marker, `mv -T`). Fresh setup builds the venv with it; `remote upgrade` ensures it before any stop/backup/guard and rebuilds a venv whose Python is too old; failures raise `DANGO-D024` | `ensure_server_python`, `prepare_upgrade`, `venv_python_in_range`, `ServerPythonError`, `PYTHON_BUILDS`, `host_python_script`, `install_script`, `link_check_arm` |
| `cloud/pushed_requirements.py` | Root installs `requirements.txt` / `scripts/requirements.txt` only from the pusher's local copies (private upload), refusing editable, local-path, nested, non-http(s) index and credential-bearing lines; the pip install runs under a trap that removes its private `dango-req-*` directory | `check_requirements`, `install_pushed_requirements`, `REQUIREMENT_FILES` |
| `cloud/remote_launch.py` | Shell-script builder to start a command in the background on a remote host with `cd` guard and liveness check (shared by `remote sync` and MCP `remote_sync`) | `build_background_launch` |
| `cloud/_server_templates.py` | Config file templates (systemd, Caddy, fail2ban, backup timer, etc.); both Caddyfiles answer a static 503 with `Retry-After` (`handle_errors` for 502/503/504) while dango-web is not up | `build_caddyfile`, `build_systemd_unit`, `SYSTEMD_UNIT`, `CADDYFILE`, `SYSTEMD_BACKUP_SERVICE`, `SYSTEMD_BACKUP_TIMER`, etc. |

## Import Patterns

### Preferred (canonical):
```python
# Shared infrastructure
from dango.platform import DockerManager, ServiceStatus
from dango.platform.common.startup import run_pending_migrations, start_docker_services

# Scheduling (TASK-036+)
from dango.platform.scheduling import SchedulerService, ResilienceConfig, run_with_resilience
from dango.platform.scheduling import record_start, record_completion, get_schedule_history
from dango.platform.scheduling.history import get_average_duration, get_last_run
from dango.platform.scheduling.jobs import run_scheduled_sync, run_scheduled_dbt

# Local-only components
from dango.platform.local.watcher_lifecycle import start_file_watcher, get_watcher_status
from dango.platform.local.network import NetworkConfig

# Cloud config (in config module)
from dango.config import CloudConfig

# Cloud clients (TASK-022+)
from dango.platform.cloud import DigitalOceanClient, SpacesClient

# SSH management (TASK-024)
from dango.platform.cloud import SSHManager, CommandResult
from dango.platform.cloud.ssh import SSHManager, CommandResult  # also valid

# Provisioning (TASK-023)
from dango.platform.cloud import provision_droplet, suggest_nearest_region, SIZE_TIERS

# Firewall management (TASK-025)
from dango.platform.cloud import create_default_firewall, add_allowed_ip, restrict_web_to_ips

# Domain management (TASK-027)
from dango.platform.cloud import check_dns, set_domain, remove_domain, build_caddyfile

# Backup & rollback (TASK-035)
from dango.platform.cloud import create_backup, rollback, list_local_backups
from dango.platform.cloud.backup import BackupManifest, BackupResult, RestoreResult

# File sync (TASK-028)
from dango.platform.cloud import SyncResult, sync_project_files
from dango.platform.cloud.file_sync import SyncResult, sync_project_files  # also valid

# Push deploy (TASK-030)
from dango.platform.cloud import DeployLock, DeployResult, push_deploy
from dango.platform.cloud.deployer import DeployLock, DeployResult, push_deploy  # also valid

# Deployment journal (P8-004)
from dango.platform.cloud import DeploymentRecord, write_local_journal, read_remote_journal
from dango.platform.cloud.deploy_journal import get_latest_deployment  # also valid

# Scheduled backup (TASK-103, runs on server)
from dango.platform.cloud.scheduled_backup import run_scheduled_backup, list_spaces_backups

# Resize (TASK-104)
from dango.platform.cloud import resize_droplet, ResizeResult, validate_size_slug
from dango.platform.cloud.resize import generate_dbt_profiles_yml, regenerate_dbt_profiles

# Migrate (TASK-105)
from dango.platform.cloud import migrate_server, MigrateResult

# Upgrade (TASK-106)
from dango.platform.cloud import upgrade_dango, UpgradeResult, validate_version_string
from dango.platform.cloud.upgrade import check_versions

# Sync subprocess (R10-N)
from dango.platform.sync_process import launch_sync_subprocess, poll_sync_status
from dango.platform.sync_process import poll_sync_status_blocking, cleanup_sync_status
```

### Also valid (backwards-compatible shims):
```python
# These still work — shims re-export from local/
from dango.platform.network import NetworkConfig
from dango.platform.watcher_lifecycle import get_watcher_status
```

### Test patches MUST use canonical paths:
```python
# CORRECT — patches the actual function
@patch("dango.platform.local.watcher_lifecycle.is_process_running")

# WRONG — patches the shim's re-export, not the real function
@patch("dango.platform.watcher_lifecycle.is_process_running")

# SSH tests: inject paramiko via sys.modules (paramiko is optional)
with patch.dict(sys.modules, {"paramiko": pm_mock}):
    ...  # see tests/unit/test_ssh_manager.py for the full pattern
```

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Add/modify scheduled jobs | `scheduling/scheduler.py`, `scheduling/jobs.py` | `pytest tests/unit/test_scheduler.py` |
| Query execution history | `scheduling/history.py` | `pytest tests/unit/test_execution_history.py` |
| Trigger manual sync from SSH | `scheduling/sync_trigger.py` | `pytest tests/unit/test_sync_trigger.py` |
| Configure webhook notifications | `notifications/webhook.py` | `pytest tests/unit/test_webhook.py` |
| Add a notification format | Create `notifications/{format}.py`, add dispatch in `webhook.py` | `pytest tests/unit/test_webhook.py` |
| Add a startup step for both local + cloud | `common/startup.py` | `pytest tests/unit/test_platform_startup.py` |
| Add a local-only startup step | `local/` and `cli/commands/platform.py` | `dango start` manually |
| Add cloud infrastructure | `cloud/` | `pytest tests/unit/test_digitalocean_client.py tests/unit/test_spaces_client.py` |
| Provision a Droplet | `cloud/provisioning.py` → `provision_droplet()` | `pytest tests/unit/test_provisioning.py` |
| Manage firewall rules | `cloud/firewall.py` → `add_allowed_ip()` / `restrict_web_to_ips()` | `pytest tests/unit/test_firewall.py` |
| Backup to Spaces | `cloud/spaces.py` → `SpacesClient` | `pytest tests/unit/test_spaces_client.py` |
| Manage SSH keys / remote exec | `cloud/ssh.py` → `SSHManager` | `pytest tests/unit/test_ssh_manager.py tests/unit/test_ssh_sftp.py` |
| Setup server after provisioning | `cloud/server_setup.py` → `setup_server()` | `pytest tests/unit/test_server_setup.py` |
| Configure domain / HTTPS | `cloud/domain.py` → `set_domain()` / `remove_domain()` | `pytest tests/unit/test_domain.py` |
| Create pre-deploy backup | `cloud/backup.py` → `create_backup()` | `pytest tests/unit/test_backup.py` |
| Rollback from backup | `cloud/backup.py` → `rollback()` | `pytest tests/unit/test_backup.py` |
| Sync files to remote | `cloud/file_sync.py` → `sync_project_files()` | `pytest tests/unit/test_file_sync.py` |
| Push deploy to remote | `cloud/deployer.py` → `push_deploy()` | `pytest tests/unit/test_deployer.py tests/unit/test_deployer_push.py` |
| View deployment history | `cloud/deploy_journal.py` → `read_local_journal()` / `read_remote_journal()` | `pytest tests/unit/test_deploy_journal.py` |
| Scheduled backup (server-side) | `cloud/scheduled_backup.py` → `run_scheduled_backup()` | `pytest tests/unit/test_scheduled_backup.py` |
| Resize droplet | `cloud/resize.py` → `resize_droplet()` | `pytest tests/unit/test_resize.py` |
| Migrate to new server | `cloud/migrate.py` → `migrate_server()` | `pytest tests/unit/test_migrate.py` |
| Upgrade remote Dango | `cloud/upgrade.py` → `upgrade_dango()` | `pytest tests/unit/test_upgrade.py` |
| CLI resize/upgrade; migrate refusal | `cli/commands/remote_ops.py` | `pytest tests/unit/test_remote_ops_cli.py tests/unit/test_remote_migrate_off.py` |
| Untracked-droplet warning | `cli/commands/orphan_notice.py` | `pytest tests/unit/test_orphan_notice.py` |
| CLI backup commands | `cli/commands/remote_backup.py` | `pytest tests/unit/test_remote_backup_cli.py` |
| Modify watcher logic | `local/watcher.py` | `pytest tests/unit/test_watcher_lifecycle.py` |
| Change Docker service startup | `docker.py` | `dango start` manually |
| Load/save cloud.yml | `from dango.config import ConfigLoader` → `load_cloud_config()` / `save_cloud_config()` | `pytest tests/unit/test_cloud_config_loader.py` |

## Architecture Notes

- **Metabase credential migration (1.0.10)** — `prepare_metabase_credential_migration()` is offline and does not require a persisted project ID; it only records a phase marker for projects still carrying `admin.password` in `.dango/metabase.yml`. `complete_metabase_credential_migration()` runs only after Docker's existing identity migration and Metabase readiness. It stages a protected candidate, verifies any remote rotation before promotion, refreshes already-linked SSO credentials, and removes the legacy YAML password last. Failures retain a usable credential and are retryable; state files never contain passwords, tokens, or API responses. The migration and the dashboard import authenticate, so `start`/`serve` first call `wait_for_metabase_if_needed()` (health-endpoint poll only, 120 s, skipped when nothing is pending). If the legacy YAML password is rejected, the migration adopts the SSO credential stored for the linked admin in `auth.db` (one login attempt, no remote change). `describe_migration_failure()` maps each failure reason to a message and only transient reasons say "will retry"; a permanent `current_credential_not_accepted` is remembered (non-secret inputs fingerprint plus timestamp in the state file) so later starts skip the failed login until `metabase.yml` or the stored SSO value changes or 24 h pass. After a permanent `current_credential_not_accepted`, `dango start` (not `serve`) calls `repair_admin_credential()` (`common/metabase_admin_repair.py`): it tries a retained pending credential first, else stops Metabase, runs Metabase's offline `reset-password` CLI, always restarts Metabase in `finally`, redeems the one-time token with a fresh random password, and promotes it through the migration's SSO refresh and YAML cleanup; it never deletes the volume and remembers a failure for 1 h. `dango metabase repair-admin` forces a retry (local projects only; on a server run it as the `dango` user, or from a laptop with `dango remote metabase-repair-admin`). `serve` never repairs: when the migration returned `not_required` it classifies the credential with `metabase_credential_state.metabase_admin_credential_state()` (`missing`/`unreadable` need no HTTP and print the repair commands; `rejected` is detected by a daemon thread in `serve.py` after Metabase is healthy, one login at most per start) and, for retryable migration failures, replaces "will retry on the next start" with the same commands.

- **`docker.py` is shared** — both local and cloud use `DockerManager`. Cloud may add additional services but reuses the same Docker management abstraction.
- **`render_docker_compose()` (1.0.8-AJ)** — renders `docker-compose.yml` from a project's current `DangoConfig` (`project_name`/`project_id`/`metabase_port`/`dbt_docs_port`); a pure function of config with no free-form user-customizable sections, safe to call unconditionally and repeatedly (idempotent — unchanged config produces a byte-for-byte identical file). Called once by `cli/init.py._create_docker_compose()` at `dango init`, and again by `common/startup.py`'s `start_docker_services()` before every `dango start` — the file used to be rendered only at init and never updated, so a `metabase_port`/`dbt_docs_port` change in `project.yml` (including via this module's own port-conflict error messages, which recommend exactly that edit) silently had no effect. Lives here rather than in `cli/init.py` (where it originated) because `cli/` is Level 3 and `platform/` is Level 2 — a Level 2 caller can't import Level 3.
- **Persisted project identity (1.0.8-Q9)** — `get_compose_project_name()` reads a stable `project.id` (UUID) persisted in project.yml at `dango init` time, instead of hashing the project path (the old scheme was provably unstable — path casing/symlink resolution could change the hash for the identical directory, and a moved project directory had no way to reconnect to its pre-move containers). A pre-upgrade project without `project.id` is migrated lazily: `DockerManager._resolve_or_migrate_project_id()`, called at the very start of both `start_services()` and `stop_services()` (before `compose_project_name` is read for any other purpose), persists the deterministic legacy path hash as its `project.id`. Retaining that identity is safe when Docker is unavailable and preserves stopped projects whose only surviving resource is their Metabase volume. Never re-runs once `project.id` is persisted. `get_compose_project_name()` itself falls back to the deterministic legacy hash (never a random value) for a project not yet migrated, so read-only callers invoked before the first post-upgrade start/stop stay consistent with what migration will adopt. `cloud/backup.py`'s SSH-based `stop_services()`/`start_services()` (and the CLI's `deploy_provision.py`/`remote_repair.py`/`deploy.py destroy`) read the *remote* server's persisted id via `get_remote_compose_project_name()` (SSH `cat project.yml`, same legacy-hash fallback; a project id whose first 8 characters are not lowercase hex is rejected with warning `remote_project_id_rejected` and also falls back to the legacy path hash, since the name is interpolated into remote shell commands) — a local module-level constant can't know the remote id, since it's resolved on the server itself. **Known limit:** a server whose `project.yml` id is non-hex (hand-edited/imported) gets a server-side compose name `dango-<id[:8]>` (`docker.get_compose_project_name` does not validate), so the remote helper's fallback name will not match it and remote lifecycle commands (destroy/stop/start/volume inspect) would silently target a non-existent project (destroy's check afterwards also looks under the local project's name and reports what it finds). Trigger to revisit: an imported or hand-edited non-hex project id. Do not validate `get_compose_project_name` — that would rename compose projects/volumes for existing users.
- **`up -d` must run with stdin closed (1.0.10-C1)** — `start_services()` passes `stdin=subprocess.DEVNULL`. When an existing volume's config/labels differ from `docker-compose.yml` (pre-Q12 volumes, or an edited `project.name`, which is in the volume label), Compose asks "Recreate (data will be lost)?"; with a terminal on stdin that blocks until the timeout, with stdin closed it answers No and keeps the volume. Never pass `--yes` to `up`.
- **Project-identity collision guard (1.0.8-Q8)** — defense in depth on top of Q9's fix. `DockerManager._assert_no_identity_collision()` is called right after `_resolve_or_migrate_project_id()` at the start of both `start_services()` and `stop_services()`; it reads Docker's own `com.docker.compose.project.working_dir` label via `_get_existing_container_working_dirs()` and raises `DockerIdentityCollisionError` (`dango/exceptions.py`) on a confirmed mismatch against `self.project_root`. Fails open (never blocks) if the Docker check itself can't be performed — only a confirmed mismatch raises. `stop_services()` also re-verifies via the same label check after `docker compose down` reports exit 0, since exit 0 is not proof nothing is left running. `cli/commands/docker_audit.py` (`dango docker-audit`) is the machine-wide diagnostic/cleanup companion — this guard only protects the two DockerManager methods; it does not extend to the raw `docker compose stop/start` calls in `cloud/scheduled_backup.py`, which don't go through `DockerManager` at all.
- **`local/` is local-only** — nginx routing and file watcher don't apply to cloud deployments (cloud uses Caddy, and `auto_sync=false`).
- **`common/startup.py` raises, never displays** — no `console`, `click`, or `rich` imports. Callers (CLI, cloud serve) handle all user-facing output. Exception: `setup_metabase_if_needed()` swallows setup errors into the return dict rather than raising (callers decide severity).
- **Shims for backwards compatibility** — existing code that imports from `dango.platform.watcher_lifecycle` continues to work without changes.
- **Part of `cloud/` runs on people's computers** (including Windows): for example `dango upgrade` and `dango backup restore` call the `metabase.yml` sanitiser in `cloud/backup.py`. A function there that local code reaches must not use Unix-only `os`/`signal` names or `dir_fd` unguarded (`tests/unit/test_portability_server_reach.py`).
- **`cloud/backup.py` is evolving beyond pure backup** — it also provides `stop_services()`, `start_services()`, and `verify_health()`, used by resize, migrate, and deployer as service lifecycle utilities. If more lifecycle functions accumulate, consider extracting a `service_lifecycle.py` module.
- **Backup retention is configurable via `cloud.yml`** — `BackupConfig` (in `dango/config/models.py`) controls on-server retention count and Spaces GFS tiers. `create_backup()` accepts `on_server_retention` and `include_secrets` params (defaults: 1 and False). `_apply_retention()` in scheduled_backup.py accepts `daily_retention`, `weekly_retention`, `monthly_retention` (defaults: 7, 4, 0).

## Development Patterns

### Cloud module patterns

- **S3 pagination:** DO Spaces (via boto3) paginates `list_objects_v2`. Always check `IsTruncated` and pass `ContinuationToken` in a loop — don't assume all results come in one response.
- **SSHManager guard ordering:** Check connection state before attempting operations. Guards must follow: (1) check `self._client is not None`, (2) check connection is active, (3) proceed with operation.
- **Shell injection prevention:** Never interpolate user input into SSH commands. Use parameterized approaches or validate inputs against strict patterns before building command strings.
- **SystemExit convention:** Cloud operations that encounter unrecoverable errors (invalid API key, exhausted retries) raise `SystemExit` rather than propagating implementation-specific exceptions to the CLI layer.
- **Two SSH users:** `root` for system operations (backup, rollback, domain, server setup). `dango` for project file operations (.env, .dlt/secrets.toml). Don't mix — root writes to `/srv/dango/project/` with wrong ownership.
- **Sensitive file writes:** Use `os.open()` with explicit mode (e.g., `os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)`) for files containing secrets. `Path.write_bytes()` + `chmod()` has a TOCTOU window.
- **Click cross-file command registration:** `remote_mgmt.py`, `remote_ops.py`, `remote_env.py`, and `remote_backup.py` register commands on the `remote` group from `remote.py` via bottom-of-file imports.

### Scheduling patterns

- **APScheduler dual-patch testing:** APScheduler 3.x `AsyncIOScheduler` validates jobstores via `isinstance`. Must mock both `SQLAlchemyJobStore` AND `AsyncIOScheduler` — a `MagicMock` jobstore alone gets rejected. See `test_scheduler.py` `_make_service()` helper.
- **No atomic trigger update:** APScheduler 3.x has no single API for updating a job's trigger. Update = `remove_job()` + `add_job()`. `ReloadResult.unchanged` is always empty as a consequence.
- **Cron interval estimation needs sampling:** Non-uniform crons (e.g., `0 6,18 * * *`, `0 9-17 * * 1-5`) have variable gaps. Sample 5+ intervals from `croniter` and return the minimum, not just two consecutive ticks.
- **`dbt_lock` module/function collision:** See [STANDARDS.md §7 Mocking and patching](../../STANDARDS.md#mocking-and-patching) for the workaround when patching `dango.utils.dbt_lock.DbtLock`.
- **Job function signature coupling:** `reload_schedules()` in `dango/config/schedules.py` references job function names and kwargs from `scheduling/jobs.py`. Any rename must update both files in the same PR.
- **APScheduler is untyped** — mypy can't catch type mismatches at the boundary (e.g., `JobEvent` vs `JobExecutionEvent`). Budget review time for scheduler tasks.

## Dependencies

**Imports from:**
- `dango.config` — ConfigLoader, CloudConfig (load cloud.yml)
- `dango.exceptions` — CloudError, CloudAPIError, CloudAuthError, CloudProvisioningError (cloud/)
- `dango.migrations` — apply_all_pending (startup.py)
- `dango.utils.database` — ensure_dbt_schemas (startup.py)
- `dango.utils.log_rotation` — rotate_jsonl_log (startup.py)
- `dango.utils.process` — is_process_running, kill_process (watcher_lifecycle.py)
- `dango.visualization` — setup_metabase, import_dashboards (startup.py)
- `httpx` — HTTP transport for DigitalOcean API (cloud/digitalocean.py)
- `boto3` — Spaces S3 client (cloud/spaces.py)
- `paramiko` — SSH transport (cloud/ssh.py)
- `cryptography` — Ed25519 key generation (cloud/ssh.py; core dependency)
- `watchdog` — Observer, FileSystemEventHandler (watcher.py)
- `apscheduler` — AsyncIOScheduler, SQLAlchemyJobStore (scheduling/)
- `sqlalchemy` — Required by APScheduler job store (scheduling/)
- `pydantic` — Notification config models (notifications/)
- `yaml` — Notification config loading (notifications/)

**Used by:**
- `dango.cli.commands.platform` — start/stop/status commands
- `dango.cli.commands.serve` — production foreground server
- `dango.cli.commands.remote` — rollback command
- `dango.cli.commands.remote_backup` — backup subcommands
- `dango.cli.commands.remote_ops` — resize, upgrade commands, and the switched-off migrate command
- `dango.cli.commands.deploy_provision` — provisioning orchestration
- `dango.cli.commands.remote_env` — remote env var management (uses file_sync)
- `dango.cli.commands.remote_mgmt` — remote status/logs/ssh/query
- `dango.web.routes.health` — get_watcher_status, scheduler status
- `dango.web.routes.schedules` — schedule CRUD, trigger, cancel, history, notification config
- `dango.web.app` — SchedulerService lifecycle (startup/shutdown)
- `dango.cli.commands.schedule` — CLI schedule management

## Cloud Deployment Flow

```
Local Machine                          DigitalOcean
─────────────                          ────────────

dango deploy
  ├─ deploy_wizard.py (interactive)
  ├─ deploy_provision.py
  │  ├─ ssh.py → generate_key()
  │  ├─ digitalocean.py → create       ──→  Droplet (Ubuntu 22.04)
  │  ├─ provisioning.py → wait         ←──  IP address
  │  ├─ firewall.py → create           ──→  Firewall rules
  │  ├─ server_setup.py → setup        ──→  Docker, Caddy, systemd
  │  ├─ file_sync.py → sync            ──→  Project files via SFTP
  │  └─ deployer.py → push_deploy      ──→  Build + restart services
  └─ initial_sync (web)                ──→  First data sync

dango remote push
  ├─ backup.py → create_backup         ──→  Pre-deploy backup
  ├─ file_sync.py → sync               ──→  Changed files
  └─ deployer.py → push_deploy         ──→  Rebuild + restart

dango remote rollback
  └─ backup.py → rollback              ──→  Restore from backup
```

## Remote Server Layout

```
/srv/dango/                            # Application root (root:root 0755; runtime_ownership.py)
├── project/                           # Synced project files (owner: dango)
│   ├── .dango/                        # Dango state
│   │   ├── cloud.yml                  # Cloud config (IP, region, size, etc.)
│   │   ├── state/                     # Runtime state
│   │   └── logs/                      # Activity + audit logs
│   ├── .dlt/                          # dlt config + secrets
│   ├── .env                           # Environment variables
│   ├── data/warehouse.duckdb          # DuckDB database
│   └── docker-compose.yml             # Generated Docker Compose
├── venv/                              # Python virtual environment (root-owned, no group/other write)
├── secrets/                           # dango 0700 (Metabase credential fallback)
└── backups/deploy/                    # Pre-deploy backups (root:dango 0750, files 0600)

/etc/caddy/Caddyfile                   # Reverse proxy (HTTP or HTTPS)
/etc/systemd/system/dango.service      # Dango systemd unit
/etc/systemd/system/dango-backup.*     # Scheduled backup timer + service
```

## Security Recommendations

Post-deployment hardening (not automated by Dango):

- **Cloudflare proxy:** Route traffic through Cloudflare for DDoS protection and CDN. Set Caddy to trust Cloudflare IPs for correct client IP logging.
- **UptimeRobot:** Monitor `/api/health` endpoint for uptime alerts. Free tier supports 5-minute check intervals.
- **Firewall IP restriction:** Use `dango remote firewall allow-ip` to restrict web access to known IPs during development/staging (no-domain deploys only: with a domain, keep 80/443 open or certificate renewal breaks).

## Testing

- **Scheduling:** `pytest tests/unit/test_scheduler.py tests/unit/test_scheduler_resilience.py tests/unit/test_execution_history.py tests/unit/test_sync_jobs.py tests/unit/test_sync_trigger.py`
- **Notifications:** `pytest tests/unit/test_webhook.py tests/unit/test_slack_formatter.py`
- **Local platform:** `pytest tests/unit/test_platform_startup.py tests/unit/test_watcher_lifecycle.py`
- **Cloud modules:** `pytest tests/unit/test_digitalocean_client.py tests/unit/test_spaces_client.py tests/unit/test_ssh_manager.py tests/unit/test_ssh_sftp.py tests/unit/test_provisioning.py tests/unit/test_firewall.py tests/unit/test_server_setup.py tests/unit/test_domain.py tests/unit/test_backup.py tests/unit/test_file_sync.py tests/unit/test_deployer.py tests/unit/test_deployer_push.py tests/unit/test_deploy_journal.py tests/unit/test_scheduled_backup.py tests/unit/test_resize.py tests/unit/test_migrate.py tests/unit/test_upgrade.py`
- **Manual:** `dango start` (local platform), `dango deploy` (cloud provisioning)

## Don't Modify

| File | Reason |
|------|--------|
| `cloud/__init__.py` export list | Other modules depend on re-exported symbols; changes break downstream imports |
| `cloud/deploy_journal.py` JSONL format | CLI (`remote history`) and web UI (`/api/deployments/history`) both parse this format |
| `cloud/_server_templates.py` systemd unit structure | Running servers depend on the exact systemd unit format |
| `local/` watcher event format | Web UI parses watcher status responses |
