# notebooks/

## Purpose

Marimo notebook server lifecycle, DuckDB read-only snapshots, file-level locking for concurrent editing protection, and HTTP/WebSocket reverse proxy utilities. CLI commands for creating, listing, and opening notebooks.

## Files

| File | Lines | Purpose | Key Exports |
|------|-------|---------|-------------|
| `__init__.py` | ~45 | Re-exports public symbols | All public API |
| `access_token.py` | ~110 | Per-start Marimo token file (`.dango/state/marimo.token`, 0600), the open URL carrying `access_token`, private 0600 log, start lock | `create_token_file()`, `read_token()`, `remove_token_file()`, `marimo_open_url()`, `open_private_log()`, `start_lock()` |
| `marimo_process.py` | ~186 | Stop helpers for the Marimo process (process-group SIGTERM/SIGKILL, wait-for-gone) | `_stop_marimo_process()`, `_stop_runner_process()`, `_stop_unready_process()`, `write_runner_record()` |
| `protection.py` | ~45 | Restart a tokenless pre-fix local Marimo; drop stale token file | `ensure_marimo_protected()` |
| `manager.py` | ~472 | Marimo process lifecycle (PID file, start/stop/status) + idle auto-shutdown + cloud base-url | `get_marimo_pid_file_path()`, `start_marimo()`, `stop_marimo()`, `get_marimo_status()`, `start_idle_checker()`, `stop_idle_checker()` |
| `snapshot.py` | ~175 | DuckDB snapshot management | `create_snapshot()`, `list_snapshots()`, `cleanup_snapshots()` |
| `locking.py` | ~285 | File-level notebook locking via `notebook_locks` table | `acquire_lock()`, `release_lock()`, `refresh_lock()`, `force_release_lock()`, `expire_stale_locks()`, `is_locked()`, `get_lock_info()`, `copy_locked_notebook()` |
| `safe_files.py` | ~110 | Copies a notebook file without following links: the source must be a regular file, and the destination must not exist (a dangling link counts as existing; checked with `lstat` first because a Windows create follows a link at the name and has no `O_NOFOLLOW`). Used by notebook create and `copy_locked_notebook`. Local code: Windows, macOS, Linux | `copy_regular_file()`, `UnsafeFileError` |
| `proxy.py` | ~186 | HTTP + WebSocket reverse proxy to Marimo | `proxy_to_marimo()`, `proxy_websocket_to_marimo()` |
| `templates/__init__.py` | ~5 | Package marker | — |
| `templates/explore.py` | ~57 | Data exploration starter template | `app` (marimo.App) |
| `templates/quality.py` | ~67 | Data quality starter template | `app` (marimo.App) |
| `templates/blank.py` | ~17 | Minimal blank starter template | `app` (marimo.App) |

## Architecture

```
CLI (notebook new/open/list, snapshot)
  │
  ├─ manager.py       Marimo server lifecycle (PID file at .dango/marimo.pid)
  ├─ snapshot.py       DuckDB snapshots (.dango/snapshots/)
  ├─ locking.py        Lock management (notebook_locks table in .dango/dango.db)
  └─ proxy.py          HTTP + WS proxy (used by web routes in P7-008)
```

### Key Design Decisions

- **Marimo runs headless.** Cloud: `--no-token` behind Caddy `forward_auth` / the dango-web proxy (session + same-origin checked). Local: nothing sits in front of Marimo, so it starts with a random per-start `--token-password-file` (never argv; removed on stop) and every Dango-opened URL carries `access_token`. The readiness probe uses Marimo's public `/health`.
- **Cell executions are not attributable.** Notebook cells run inside one shared Marimo process as the server user, so only notebook create/copy/delete/force-release/restart events reach the audit log (`web/routes/notebooks.py`); what a cell does cannot be traced to a person. State this in the user docs (D1).
- **Snapshots use `shutil.copy2()`** — simple file copy of `data/warehouse.duckdb`. DuckDB single-writer constraint means notebooks need read-only copies.
- **Locks are time-limited** (15 minutes) — expired locks are garbage-collected automatically on every lock operation.
- **Proxy is bidirectional** — HTTP proxy for REST, WebSocket proxy for Marimo's reactive kernel communication.

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Change Marimo server flags | `manager.py` (`start_marimo()` subprocess args) | `pytest tests/unit/test_notebook_manager.py` |
| Change lock duration | `locking.py` (`_LOCK_DURATION_MINUTES`, SQL `'+15 minutes'`) | `pytest tests/unit/test_notebook_locking.py` |
| Add a new template | `templates/{name}.py` + update CLI `--template` choices in `cli/commands/notebook.py` | `dango notebook new --template <name> --name test` |
| Change snapshot retention | `snapshot.py` (`cleanup_snapshots()` `keep` parameter) | `pytest tests/unit/test_notebook_snapshot.py` |
| Modify proxy headers | `proxy.py` (`_HOP_BY_HOP` frozenset) | `pytest tests/unit/test_notebook_proxy.py` |

## Dependencies

**Imports from:**
- `dango.utils.process` — `is_process_running()`, `kill_process()` (manager.py)
- `dango.utils.dango_db` — `connect()` context manager (locking.py)
- `dango.config.loader` — `ConfigLoader` (manager.py: reads `marimo_port` from config)
- `dango.auth.audit` — `AuditEvent`, `log_auth_event()` (used by CLI commands)
- `httpx` — HTTP proxy transport (proxy.py)
- `websockets` — WebSocket proxy transport (proxy.py)
- `marimo` — Referenced in templates (not imported by module code)

**Used by:**
- `dango/cli/commands/notebook.py` — `notebook` CLI group + `snapshot` command
- `dango/cli/commands/platform.py` — Marimo stop in `dango stop`
- `dango/web/routes/` — proxy utilities wired by P7-008

## Database Tables

Located in `.dango/dango.db` (managed by `dango/utils/dango_db.py`):

- **`notebook_locks`** — `notebook_id` (PK), `locked_by`, `locked_at`, `expires_at`, `last_heartbeat_at` (added via `_ADDITIVE_DDL`)
- **`notebook_metadata`** — `id` (PK), `name`, `description`, `created_by`, `created_at`, `updated_at`

## Testing

```
pytest tests/unit/test_notebook_manager.py tests/unit/test_notebook_snapshot.py \
  tests/unit/test_notebook_locking.py tests/unit/test_notebook_proxy.py \
  tests/unit/test_notebook_cli.py -v
```

## Don't Modify

| Item | Reason |
|------|--------|
| PID file path (`.dango/marimo.pid`) | `cli/commands/platform.py` reads this to stop Marimo |
| `notebook_locks` / `notebook_metadata` schema | Schema defined in `utils/dango_db.py`, shared across modules |
| Snapshot filename format (`warehouse_{user}_{ts}.duckdb`) | `_parse_snapshot_filename()` and `list_snapshots()` depend on this format |
