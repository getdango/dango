# Dango

Data platform for small teams: **dlt** (ingestion) + **DuckDB** (warehouse) + **dbt** (transformation) + **Metabase** (visualization). One `pip install getdango` + `dango start` boots the full stack.

See [ARCHITECTURE.md](ARCHITECTURE.md) for system diagram, data flow, and cross-module workflows.

## Quick Routing Table

| Task Type | Go To | Read First |
|-----------|-------|------------|
| CLI commands | `dango/cli/` | [`dango/cli/CLAUDE.md`](dango/cli/CLAUDE.md) |
| Data ingestion / sync | `dango/ingestion/` | [`dango/ingestion/CLAUDE.md`](dango/ingestion/CLAUDE.md) |
| OAuth / token flows | `dango/oauth/` | [`dango/oauth/CLAUDE.md`](dango/oauth/CLAUDE.md) |
| Web UI / API endpoints | `dango/web/` | [`dango/web/CLAUDE.md`](dango/web/CLAUDE.md) |
| Config loading / models | `dango/config/` | [`dango/config/CLAUDE.md`](dango/config/CLAUDE.md) |
| Dashboards / Metabase | `dango/visualization/` | [`dango/visualization/CLAUDE.md`](dango/visualization/CLAUDE.md) |
| dbt / transformations | `dango/transformation/` | [`dango/transformation/CLAUDE.md`](dango/transformation/CLAUDE.md) |
| Token encryption / keychain | `dango/security/` | [`dango/security/CLAUDE.md`](dango/security/CLAUDE.md) |
| Shared utilities | `dango/utils/` | [`dango/utils/CLAUDE.md`](dango/utils/CLAUDE.md) |
| Logging / diagnostics | `dango/logging.py` | Module docstring |
| Database migrations | `dango/migrations/` | [`dango/migrations/CLAUDE.md`](dango/migrations/CLAUDE.md) |
| Docker / file watcher / cloud / scheduling / notifications | `dango/platform/` | [`dango/platform/CLAUDE.md`](dango/platform/CLAUDE.md) |
| Scheduling / job orchestration | `dango/platform/scheduling/` | [`dango/platform/scheduling/CLAUDE.md`](dango/platform/scheduling/CLAUDE.md) |
| Notifications / webhooks | `dango/platform/notifications/` | [`dango/platform/notifications/CLAUDE.md`](dango/platform/notifications/CLAUDE.md) |
| Jinja2 templates / Dockerfiles | `dango/templates/` | [`dango/templates/CLAUDE.md`](dango/templates/CLAUDE.md) |
| Auth / users / sessions | `dango/auth/` | [`dango/auth/CLAUDE.md`](dango/auth/CLAUDE.md) |
| Notebooks | `dango/notebooks/` | [`dango/notebooks/CLAUDE.md`](dango/notebooks/CLAUDE.md) |
| Data governance | `dango/governance/` | [`dango/governance/CLAUDE.md`](dango/governance/CLAUDE.md) |
| Monitoring / analysis | `dango/analysis/` | [`dango/analysis/CLAUDE.md`](dango/analysis/CLAUDE.md) |

## Don't Read First

| Path | Reason |
|------|--------|
| `dango/ingestion/dlt_sources/` | 127 files. Helper files (`helpers/`) are custom Dango code; vendored connectors rarely modified. |
| `dango/web/static/` | Frontend HTML/CSS/JS assets. |
| `tests/` | Read source module first, then find its tests. |
| `dango/ingestion/sources/registry.py` | 2785-line metadata registry. Only when adding a new source. |
| `dango/templates/` | Jinja2 templates. Only when modifying project init or model generation. |

## Decision Tree

When unsure which module to look at:

- **HOW data gets into DuckDB** → `ingestion/`
- **HOW data gets transformed after loading** → `transformation/`
- **WHAT user sees in browser:**
  - Metabase dashboards → `visualization/`
  - Dango web UI → `web/`
  - Terminal commands → `cli/`
- **WHERE credentials are stored:**
  - OAuth flow (Google, Facebook) → `oauth/`
  - Token encryption (keychain) → `security/`
  - Config file format (`.dango/*.yml`) → `config/`
- **Shared utility** (locking, logging, DB helpers) → `utils/`
- **HOW schema drift / PII is detected** → `governance/`
- **HOW metrics are tracked / compared** → `analysis/`
- **Marimo notebooks** → `notebooks/`
- **Docker containers / file watching** → `platform/`
- **HOW scheduled jobs run** → `platform/scheduling/`
- **HOW notifications are sent** → `platform/notifications/`
- **HOW code gets deployed to the cloud** → `platform/cloud/`
- **CLI for cloud operations** → `cli/commands/remote*.py`, `cli/commands/deploy*.py`
- **HOW to browse the data catalog** → `web/routes/catalog.py` (data access), `web/templates/catalog.html` (UI)
- **HOW user auth / login / sessions work** → `auth/`
- **Still unsure** → read `ARCHITECTURE.md` §6 (Cross-Module Workflows)

## Repository Structure

```
dango/                          # Python package source
├── __init__.py
├── logging.py                  # Level 0 — Structured logging (structlog + stdlib)
├── cli/                        # Level 3 — Click CLI (primary user interface)
│   ├── __init__.py             # Shared Console instance
│   ├── main.py                 # Slim entry point — registers commands
│   ├── commands/               # Command modules (extracted from main.py by TASK-005)
│   │   ├── __init__.py         # Package marker
│   │   ├── auth.py             # auth group (13 subcommands)
│   │   ├── cleanup.py          # cleanup old logs, dbt artifacts, Python cache
│   │   ├── oauth.py            # oauth group + 10 subcommands
│   │   ├── config_cmd.py       # config group (validate/show/do-token)
│   │   ├── dashboard.py        # dashboard group (provision)
│   │   ├── data.py             # db group (status/clean) + validate
│   │   ├── metabase_cmd.py     # metabase group (save/load/refresh)
│   │   ├── model.py            # model group (add/remove)
│   │   ├── platform.py         # start/stop/status + port helpers
│   │   ├── project.py          # init/rename/info
│   │   ├── source.py           # source group (add/list/remove/edit/inspect-state) + sync
│   │   ├── transform.py        # run/docs/generate
│   │   ├── upgrade.py          # local Dango upgrade via pip + migrations
│   │   ├── web.py              # web dev server
│   │   ├── serve.py            # serve production foreground server
│   │   ├── deploy.py           # deploy group (wizard default, --byos, destroy)
│   │   ├── deploy_wizard.py    # Interactive deploy wizard + BYOS
│   │   ├── deploy_provision.py # Provisioning orchestration + BYOS
│   │   ├── dev.py              # dev group (default run + clean) — branch-based dbt dev
│   │   ├── migrate.py          # migrate group (status, run)
│   │   ├── remote.py           # remote group + push/rollback/firewall/domain
│   │   ├── remote_env.py       # remote env subgroup (set/get/list/delete)
│   │   ├── remote_ops.py       # remote upgrade/resize/migrate
│   │   ├── remote_report.py    # literal (markup-escaped, unwrapped) output helpers for remote upgrade/resize/migrate
│   │   ├── remote_backup.py    # remote backup subgroup
│   │   ├── remote_auth.py      # remote auth subgroup (add-user/list-users/remove-user/reset-password)
│   │   ├── remote_repair.py    # remote repair/reset-metabase
│   │   ├── remote_mgmt.py      # remote status/logs/ssh/query/history
│   │   ├── schedule.py         # schedule group (add/list/remove/status/enable/disable/webhook)
│   │   ├── governance.py       # governance group (accept/drift-report/pii-report)
│   │   ├── notebook.py         # notebook group (new/open)
│   │   ├── snapshot.py         # snapshot group (add/list/run/db) — dbt snapshots + DuckDB snapshots
│   │   └── analyze.py          # monitor group + analyze alias
│   ├── init.py                 # Project initialization wizard
│   ├── wizard.py               # Interactive setup wizards
│   ├── source_wizard.py        # Source configuration wizard
│   ├── model_wizard.py         # dbt model creation wizard
│   ├── oauth.py                # OAuth setup commands
│   ├── helpers/                # CLI helper subpackage (TASK-006)
│   │   ├── __init__.py         # Package marker
│   │   ├── port_manager.py     # Port checking utilities
│   │   ├── process_manager.py  # FastAPI server process management
│   │   └── start_guard.py      # What a failed `dango start` says and undoes
│   ├── utils.py                # CLI display helpers + project context
│   ├── db_helpers.py           # Database inspection helpers
│   ├── env_helpers.py          # Environment setup helpers
│   ├── schema_manager.py       # Schema management
│   └── validate.py             # Validation commands
│
├── auth/                       # Level 1 — User authentication & access control
│   ├── __init__.py             # Re-exports 96 public symbols
│   ├── models.py               # Role, User, Session, APIKey Pydantic models
│   ├── database.py             # SQLite CRUD (WAL mode)
│   ├── security.py             # Bcrypt hashing, token generation
│   ├── sessions.py             # Session + API key lifecycle
│   ├── permissions.py          # 29 permissions, 3 role mappings
│   ├── lockout.py              # Brute-force protection (5 attempts / 15-min)
│   ├── audit.py                # 22 event types → .dango/logs/audit.jsonl
│   ├── admin.py                # Bootstrap admin, config path helpers
│   ├── totp.py                 # TOTP 2FA + recovery codes
│   ├── oauth_login.py          # OAuth provider ABC + Google/GitHub
│   ├── metabase_sync.py        # Sync users/roles to Metabase
│   └── metabase_bridge.py      # Async SSO session bridging
│
├── governance/                 # Level 1 — Data governance (schema drift + PII scanning)
│   ├── __init__.py             # Re-exports public API
│   ├── models.py               # Pydantic V2 response models
│   ├── schema_drift.py         # Schema drift detection engine
│   ├── pii_detector.py         # PII scanning engine
│   └── pii_overrides.py        # PII override CRUD
│
├── notebooks/                  # Level 1 — Marimo notebook management
│   ├── __init__.py             # Re-exports public symbols
│   ├── manager.py              # Marimo process lifecycle
│   ├── locking.py              # File-level notebook locking
│   ├── snapshot.py             # DuckDB snapshot management
│   ├── proxy.py                # HTTP + WebSocket reverse proxy
│   └── templates/              # Marimo starter templates (explore, quality, blank)
│
├── analysis/                   # Level 1 — Metric monitoring + comparison engine
│   ├── __init__.py             # Public API re-exports
│   ├── models.py               # Pydantic V2 models (MetricConfig, ComparisonResult, etc.)
│   ├── config.py               # YAML config load/save
│   ├── comparisons.py          # Comparison engine + trend detection
│   ├── drilldown.py            # Drill-down engine
│   ├── metrics.py              # Orchestration: execute → store → compare
│   ├── templates.py            # Pre-built metric templates for common sources
│   └── formatter.py            # Result categorization + display formatting
│
├── web/                        # Level 2 — FastAPI web server
│   ├── app.py                  # Entry point — routers, middleware, admin bootstrap
│   ├── models.py               # Pydantic request/response DTOs (incl. auth DTOs)
│   ├── helpers.py              # Shared helpers: DuckDB queries, config, logging
│   ├── middleware/             # Request middleware
│   │   ├── auth.py             # Session/API key auth + CSRF check
│   │   └── rate_limit.py       # Rate limiting
│   ├── routes/                 # Route modules
│   │   ├── __init__.py         # Package marker
│   │   ├── auth.py             # Login/logout, OAuth, invite, API keys
│   │   ├── auth_2fa.py         # TOTP 2FA endpoints
│   │   ├── users.py            # Admin user CRUD
│   │   ├── health.py           # /api/health, /api/status, /api/watcher/status, /api/health/platform
│   │   ├── config.py           # /api/config, /api/metabase-config
│   │   ├── sources.py          # /api/sources, /api/sources/{name}/details
│   │   ├── sync.py             # /api/sources/{name}/sync + run_sync_task()
│   │   ├── logs.py             # /api/logs, /api/sources/{name}/logs
│   │   ├── dbt.py              # /api/dbt/models, /api/dbt/models/{name}/run + dbt docs proxy
│   │   ├── upload.py           # CSV upload/list/delete
│   │   ├── websocket.py        # ConnectionManager, ws_manager, /ws
│   │   ├── ui.py               # /, /health, /logs, /login, /account, /admin/users
│   │   ├── metabase_proxy.py   # Metabase reverse proxy + SSO session
│   │   ├── secrets.py          # Secrets + OAuth credential management (admin-only)
│   │   ├── telemetry.py        # Telemetry status/toggle API + /settings/telemetry page (admin-only)
│   │   ├── oauth_connect.py    # Web-based OAuth connect/callback
│   │   ├── catalog.py          # Data catalog: columns, profiling, lineage, impact, models, search
│   │   ├── governance.py       # Schema drift + PII results API
│   │   ├── monitoring.py       # Monitor results, run trigger, history
│   │   ├── notebooks.py        # Notebook management API + page route
│   │   └── initial_sync.py     # Initial data sync after first deploy
│   ├── templates/              # Jinja2 page templates
│   │   ├── login.html          # Alpine.js two-step login (credentials → totp)
│   │   ├── change_password.html # First-login password change
│   │   ├── admin_users.html    # Admin user management
│   │   ├── account.html        # User account settings
│   │   ├── invite.html         # Invite acceptance page
│   │   ├── secrets.html        # Secrets management page
│   │   ├── telemetry.html      # Telemetry settings page (4-provider toggle table)
│   │   ├── schedules.html      # Schedule management page
│   │   ├── notebooks.html      # Notebook management page
│   │   ├── catalog.html        # Data catalog page
│   │   └── monitoring.html     # Monitoring page (unused — retained for future use)
│   └── static/                 # Frontend HTML/CSS/JS
│
├── visualization/              # Level 2 — Metabase integration
│   ├── metabase.py             # Metabase API
│   └── dashboard_manager.py    # Dashboard export/import
│
├── platform/                   # Level 2 — Docker, network, file watcher, scheduling
│   ├── __main__.py             # Platform CLI entry point
│   ├── docker.py               # Docker Compose lifecycle (shared local + cloud)
│   ├── CLAUDE.md               # Module navigation doc
│   ├── common/                 # Shared startup helpers (local + cloud)
│   │   └── startup.py          # run_pending_migrations, start_docker_services, etc.
│   ├── local/                  # Local-only components
│   │   ├── network.py          # NetworkConfig, NginxManager, HostsManager
│   │   ├── watcher.py          # File change detection
│   │   ├── watcher_lifecycle.py # Watcher subprocess lifecycle
│   │   └── watcher_runner.py   # Background watcher process
│   ├── scheduling/             # APScheduler-based job scheduling (TASK-036+)
│   │   ├── scheduler.py        # SchedulerService (lifecycle, events, cancellation)
│   │   ├── resilience.py       # Retry, timeout, cancellation
│   │   ├── history.py          # Execution history tracking
│   │   ├── jobs.py             # Module-level job functions
│   │   └── sync_trigger.py     # Server-side manual sync runner
│   ├── notifications/          # Webhook notifications (TASK-043+)
│   │   ├── webhook.py          # Event types, config, async sender
│   │   └── slack.py            # Slack Block Kit formatter
│   ├── cloud/                  # Cloud components (TASK-022+)
│   │   ├── __init__.py         # Re-exports 69 symbols
│   │   ├── digitalocean.py     # DO REST API v2 client
│   │   ├── provisioning.py     # Size tiers, regions, provision_droplet()
│   │   ├── firewall.py         # Firewall lifecycle, IP allowlisting
│   │   ├── spaces.py           # DO Spaces (S3-compatible via boto3)
│   │   ├── ssh.py              # SSH key mgmt, TOFU, exec/SFTP
│   │   ├── server_setup.py     # Server setup orchestration (16 steps)
│   │   ├── server_status.py    # Server metrics + service status
│   │   ├── domain.py           # DNS check, domain set/remove
│   │   ├── backup.py           # Backup + rollback + service lifecycle
│   │   ├── file_sync.py        # Project file sync (SFTP + rsync)
│   │   ├── rsync_transport.py  # rsync over ssh, verifying the pinned host key
│   │   ├── deployer.py         # Push deploy workflow + deploy lock
│   │   ├── deploy_journal.py   # Append-only JSONL deployment history
│   │   ├── scheduled_backup.py # Server-side scheduled backup
│   │   ├── resize.py           # In-place droplet resize
│   │   ├── migrate.py          # Server migration via Spaces
│   │   ├── upgrade.py          # Remote Dango version upgrade
│   │   └── _server_templates.py # Config file templates
│   │   # Backwards-compatible shims (re-export from local/):
│   ├── network.py              # → local/network.py
│   ├── watcher.py              # → local/watcher.py
│   ├── watcher_lifecycle.py    # → local/watcher_lifecycle.py
│   └── watcher_runner.py       # → local/watcher_runner.py
│
├── ingestion/                  # Level 1 — Data loading
│   ├── dlt_runner.py           # ⚠ monolithic — orchestrates full sync pipeline
│   ├── csv_loader.py           # Multi-format file loading with dedup
│   ├── sources/
│   │   └── registry.py         # Source metadata (34 source types)
│   └── dlt_sources/            # 127 files — helper files are custom Dango code (safe to modify); vendored connectors should not be changed
│
├── transformation/             # Level 1 — dbt model generation & execution
│   ├── __init__.py             # run_dbt_models(), generate_dbt_docs()
│   └── generator.py            # DbtModelGenerator
│
├── oauth/                      # Level 1 — OAuth flows
│   ├── __init__.py             # OAuthManager
│   ├── providers.py            # Google, Facebook providers
│   ├── storage.py              # Credential CRUD in .dlt/secrets.toml
│   ├── router.py               # FastAPI OAuth callback endpoints
│   ├── validation.py           # Live token validation + refresh checking
│   └── web_flow.py             # Browser-based OAuth for cloud deployments
│
├── config/                     # Level 0 — Configuration & credentials
│   ├── models.py               # Pydantic models (DangoConfig, DataSource, etc.)
│   ├── loader.py               # ConfigLoader — loads project.yml, sources.yml
│   ├── helpers.py              # Convenience functions (find_project_root, get_config, load_config, save_config)
│   ├── credentials.py          # CredentialManager — manages .dlt/secrets.toml, .env
│   └── exceptions.py           # Config-specific exceptions
│
├── utils/                      # Level 0 — Shared utilities
│   ├── process.py              # Generic process utilities (is_process_running, kill_process)
│   ├── dbt_lock.py             # DbtLock — single-writer DuckDB serialization
│   ├── activity_log.py         # Append-only JSON activity log
│   ├── sync_history.py         # Per-source sync results
│   ├── database.py             # Schema creation helpers
│   ├── db_health.py            # DuckDB health checks + component disk breakdown + orphan detection
│   ├── dbt_status.py           # dbt model status tracking
│   ├── log_rotation.py         # JSONL log rotation with gzip compression
│   ├── data_validation.py      # Data validation utilities
│   ├── env_file.py             # .env file parsing and serialization
│   ├── dango_db.py             # SQLite context manager for .dango/dango.db + schema init
│   ├── post_sync.py            # Post-sync hook dispatcher
│   ├── git_info.py             # Git repository info + deployment guardrails
│   └── query_connection.py     # Locked read-only DuckDB connection for user/agent SQL
│
├── migrations/                 # Level 0 — Database migration framework
│   ├── __init__.py             # Public API: apply_all_pending(), get_all_status()
│   └── runner.py               # MigrationRunner, MigrationInfo, MigrationStatus
│
├── security/                   # Level 0 — Token encryption
│   └── token_storage.py        # SecureTokenStorage (OS keychain + Fernet)
│
└── templates/                  # Level 0 — Jinja2 templates & Dockerfiles
    ├── docker-compose.yml.j2
    ├── Dockerfile.metabase
    ├── nginx.conf.j2
    └── dbt/                    # dbt model templates

tests/
├── unit/                       # Unit tests (pytest -m unit)
├── integration/                # Integration tests (pytest -m integration)
└── fixtures/                   # Static test fixture files
```

## Key Architectural Concepts

### Module Dependency Hierarchy

| Level | Role | Modules |
|-------|------|---------|
| 0 (base) | No dango imports | `config/`, `utils/`, `security/`, `migrations/`, `templates/`, `logging.py` |
| 1 (core) | Imports Level 0 only | `auth/`, `oauth/`, `ingestion/`, `transformation/`, `governance/`, `notebooks/`, `analysis/` |
| 2 (platform) | Imports Level 0–1 | `platform/`, `web/`, `visualization/` |
| 3 (ui) | Imports any level | `cli/` |

Imports flow downward only. Same-level imports are allowed if non-circular. See `ARCHITECTURE.md` §3 for full rules.

### Single-Writer DuckDB

DuckDB allows only one writer process at a time. All write operations are serialized through `DbtLock` in `utils/dbt_lock.py` (file-based lock at `.dango/state/dbt.lock`). Concurrent reads during writes are allowed. See `ARCHITECTURE.md` §5.

### Live-Data Safety Rule

Never change live data until its replacement is ready. Build the new copy beside the old one, check it, then swap. A failure or kill at any step must leave the old data intact and either finish the swap or refuse the next sync with a documented recovery.

Before marking such a change ready:

- Kill or interrupt the code at every step of the new write sequence and show rows exact afterwards.
- Try odd or hostile values for every file the code reads back (garbage, huge, symlink, unreadable, older format, hand-made) so the user is never trapped.
- Run the shared-state cases (two sources sharing a pipeline_name or dataset, upgrade from 1.0.14, restore, undo, catch-up, staged refresh).
- Make every user-facing sentence true in both the local and the server (`DLT_DATA_DIR`) layout.

### Monolithic Files

These files exceed 500 lines (counts are approximate; `scripts/doc_counts.py` prints current values, and a test fails if one drifts more than 10%). One has planned refactoring; the rest are exempt (stable MVP code).
Full exemption registry: [`docs/file-exemptions.yml`](docs/file-exemptions.yml)

| File | Lines (approx.) | Refactoring Task |
|------|-----------------|-----------------|
| `ingestion/dlt_runner.py` | 5566 | — (exempt, too risky) |
| `ingestion/sources/registry.py` | 2785 | — (metadata-only) |
| `cli/source_wizard.py` | 2421 | — |
| `visualization/metabase.py` | 2152 | — |
| `cli/init.py` | 1705 | — |
| `visualization/dashboard_manager.py` | 1279 | — |
| `cli/commands/platform.py` | 1551 | — (extracted from main.py by TASK-005) |
| `web/routes/auth.py` | 887 | — (split evaluated in DOC-025: exempt, security-critical) |
| `cli/commands/oauth.py` | 940 | — (renamed from auth.py by TASK-093) |
| `web/app.py` | 580 | — (background Metabase sync in v1.0.1) |
| `web/helpers.py` | 1153 | — (extracted from app.py by TASK-085) |
| `ingestion/csv_loader.py` | 2338 | — |
| `platform/sync_process.py` | 682 | — (subprocess launch + crash handling) |
| `platform/scheduling/jobs.py` | 1654 | — (module-level job functions) |
| `utils/db_health.py` | 654 | — (R5-N5: unified orphan detection from cli/db_helpers.py) |
| `utils/post_sync.py` | 864 | — (post-sync hooks + sync notification) |
| `config/schedules.py` | 707 | — (R2-D13b: trigger comparison in reload) |
| `web/routes/schedules.py` | 721 | — (schedule read-only, history, trigger, notifications) |
| `web/routes/notebooks.py` | 702 | — (notebook management API + heartbeat lock expiry + WS notify) |
| `web/routes/upload.py` | 874 | — (extracted from app.py by TASK-085) |
| `oauth/providers.py` | 762 | — |
| `platform/cloud/ssh.py` | 910 | — (SSH key mgmt, TOFU, exec/SFTP) |
| `cli/commands/source.py` | 1271 | — (extracted from main.py by TASK-005; 1.0.8-Q7 added `inspect-state`) |
| `cli/commands/remote.py` | 777 | — (remote group + push/rollback/firewall/domain) |
| `cli/commands/remote_mgmt.py` | 695 | — (remote status/logs/ssh/query + deployment history) |
| `platform/cloud/deployer.py` | 911 | — (push deploy workflow + deploy lock + journal) |
| `cli/validate.py` | 1182 | — |
| `config/models.py` | 767 | — (Pydantic config models) |
| `cli/commands/deploy.py` | 1073 | — (deploy group with DO + BYOS routing, destroy command) |
| `cli/commands/deploy_wizard.py` | 1322 | — (interactive deploy wizard + BYOS) |
| `transformation/generator.py` | 849 | — |
| `web/routes/catalog.py` | 564 | — (data catalog: columns, profiling, lineage, impact, models, search, raw table discovery, per-source stats) |
| `web/templates/catalog.html` | 1133 | — (Alpine.js data catalog page) |
| `cli/commands/deploy_provision.py` | 1295 | — (provisioning orchestration + BYOS) |
| `platform/cloud/digitalocean.py` | 655 | — (DO REST API v2 client) |
| `platform/cloud/server_setup.py` | 847 | — (server setup + install source detection) |
| `cli/commands/auth.py` | 920 | — (13 auth subcommands) |
| `auth/database.py` | 593 | — (SQLite CRUD) |
| `web/routes/users.py` | 535 | — (admin user CRUD + invite) |
| `platform/local/watcher.py` | 524 | — |
| `cli/commands/schedule.py` | 1166 | — (schedule wizard + time customization) |
| `cli/model_wizard.py` | 510 | — |
| `cli/commands/remote_backup.py` | 805 | — (R2-D10: --from-local flag) |
| `platform/cloud/scheduled_backup.py` | 1384 | — (server-side scheduled backup) |
| `governance/schema_drift.py` | 654 | — (R9-D: breaking drift protection + accept flow) |
| `governance/pii_detector.py` | 632 | — (BUG-027/BUG-133/BUG-139/BUG-185: spaCy fallback + PERSON threshold + override application + structured data heuristic) |
| `platform/scheduling/scheduler.py` | 514 | — (1.0.8-Q: `_setup_telemetry_heartbeat()`, a fourth fixed internal scheduler job) |

## Module Documentation Index

Module CLAUDE.md files provide per-module navigation, public API, and patterns.

**Existing:**
- [`dango/CLAUDE.md`](dango/CLAUDE.md) (package root)
- [`dango/cli/CLAUDE.md`](dango/cli/CLAUDE.md)
- [`dango/config/CLAUDE.md`](dango/config/CLAUDE.md)
- [`dango/ingestion/CLAUDE.md`](dango/ingestion/CLAUDE.md)
- [`dango/oauth/CLAUDE.md`](dango/oauth/CLAUDE.md)
- [`dango/transformation/CLAUDE.md`](dango/transformation/CLAUDE.md)
- [`dango/visualization/CLAUDE.md`](dango/visualization/CLAUDE.md)
- [`dango/security/CLAUDE.md`](dango/security/CLAUDE.md)
- [`dango/utils/CLAUDE.md`](dango/utils/CLAUDE.md)
- [`dango/templates/CLAUDE.md`](dango/templates/CLAUDE.md)
- [`dango/web/CLAUDE.md`](dango/web/CLAUDE.md)
- [`dango/migrations/CLAUDE.md`](dango/migrations/CLAUDE.md)
- [`dango/auth/CLAUDE.md`](dango/auth/CLAUDE.md)

- [`dango/platform/CLAUDE.md`](dango/platform/CLAUDE.md)
- [`dango/platform/scheduling/CLAUDE.md`](dango/platform/scheduling/CLAUDE.md)
- [`dango/platform/notifications/CLAUDE.md`](dango/platform/notifications/CLAUDE.md)
- [`dango/notebooks/CLAUDE.md`](dango/notebooks/CLAUDE.md)
- [`dango/governance/CLAUDE.md`](dango/governance/CLAUDE.md)
- [`dango/analysis/CLAUDE.md`](dango/analysis/CLAUDE.md)

## Development Setup

**Prerequisites:** Python >=3.11,<3.14 (macOS: use `python3.11` — system `python3` is 3.9), Docker

```bash
# First time setup
python3.11 -m venv venv && source venv/bin/activate && pip install -e ".[dev]"

# Subsequent sessions — ALWAYS activate before any Python or git operations
source venv/bin/activate

# Run locally
dango start

# Run tests
pytest                    # all tests
pytest -m unit            # unit tests only
pytest -m integration     # integration tests only

# Code quality (config in pyproject.toml)
ruff check dango/
ruff format --check dango/
mypy dango/
```

**Local test limits** (`tests/local_limits.py`; none apply when `CI` is set): pytest-xdist is capped at 3 workers; more than 3000 selected tests are refused unless `DANGO_FULL_TESTS=1` (run the related test files, or the whole suite in CI with `gh workflow run CI --ref <branch>`); only one run of more than 500 tests per machine at a time; `tmp_path` directories are kept only for failed tests of the last run.

### Git Workflow

**Integration branch:** during a release cycle, feature branches are created off that cycle's integration branch (e.g. `v1.0.13`) and PRs target it, NOT `main`. Your session prompt or task file names the exact base branch — follow it, not the general pattern below.

All development happens on feature branches. Never commit directly to `main` or the integration branch.

```bash
# Start a task
git checkout main && git pull && git checkout -b feat/<task-name>

# Push and create PR
git push -u origin feat/<task-name>
gh pr create --base main --title "Description" --body "..."

# Merge — Option A (merge):
gh pr merge NUMBER --merge

# Merge — Option B (direct merge via API):
gh api repos/getdango/dango/pulls/NUMBER/merge -X PUT -f merge_method=merge

# If merge blocked by strict branch protection:
gh api repos/getdango/dango/pulls/NUMBER/update-branch -X PUT
# Wait ~2-3 min for CI, then retry merge

# Cleanup remote branch
gh api repos/getdango/dango/git/refs/heads/feat/<task-name> -X DELETE
```

### CI test tiers

Tests are cheap on pull requests and complete in the merge queue (rule at the top of `.github/workflows/ci.yml`, enforced by `tests/unit/test_ci_sharding.py`):

- **Pull request:** sharded tests run for Python 3.12 only. `Test (Python 3.11)` and `Test (Python 3.13)` still report, as a job that passes with the note "runs in the merge queue". `Test (Windows, Python 3.12)` (3 shards) runs on every non-draft PR, so Windows bugs surface before the queue; the queue only has to catch combination failures. Draft PRs skip every job and run them on `ready_for_review`.
- **Merge queue (`merge_group`):** the full matrix: Python 3.11, 3.12, 3.13 sharded, plus Windows always.
- **Push to an integration branch:** tests do not rerun; the merge queue already tested that commit. Nightly schedule runs are unchanged.
- **Run the full matrix on demand** (e.g. before queueing a risky change): `gh workflow run ci.yml --ref <your-branch>` (or Actions > CI > Run workflow); `workflow_dispatch` runs the same full matrix as the merge queue.

### Pre-commit hooks

Pre-commit hooks run automatically on `git commit`. The local hooks (`language: system`) use whatever `python3` is in your PATH.

**You must activate the venv before committing.** Without it, system Python (3.9 on macOS) lacks required dependencies (PyYAML, ruff, mypy) and can't parse modern type syntax (`X | None`).

```bash
# Always do this before git commit
source venv/bin/activate

# If hooks fail, check which Python is active
which python3  # should point to venv/bin/python3, not /usr/bin/python3
```

Hooks that run on every commit: trailing-whitespace, end-of-file-fixer, check-yaml, check-added-large-files, ruff, ruff-format, file-size-check, file-header-check, docstring-check, claude-md-staleness. Mypy runs only on manual invocation (`pre-commit run mypy --hook-stage manual`).

**Before pushing:** run `python3 scripts/prepush.py` (from the worktree, venv active; `--base REF`, default `origin/v1.0.15`). It runs ruff, mypy, the file-size/header/docstring/CLAUDE.md checks, the bandit baseline (if installed) and the related unit tests (`-n 3`, isolated HOME, null keyring), stopping at the first failure. It prints a reminder when a change is Windows-sensitive; wait for the Windows CI run before marking such a PR ready.
