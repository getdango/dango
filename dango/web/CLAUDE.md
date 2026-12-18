# web/

## Purpose

FastAPI web server providing REST API and WebSocket for managing Dango data pipelines. Serves the dashboard UI via Jinja2 templates, proxies Metabase and dbt docs, and exposes endpoints for source sync, CSV upload, platform health, user authentication, and admin user management.

## Files

| File | Purpose | Key Functions/Classes |
|------|---------|----------------------|
| `app.py` | Entry point: `create_app()`, middleware, router registration, lifespan context manager (incl. first-run admin creation), global exception handlers (`DangoError` → structured JSON, generic `Exception` → 500) | `create_app()`, `app` (global FastAPI instance), `lifespan()`, `dango_error_handler()`, `unhandled_error_handler()` |
| `models.py` | Pydantic request/response DTOs | `TableInfo`, `SourceStatus`, `ServiceHealth`, `SyncRequest`, `SyncResponse`, `LogEntry`, `WatcherStatus`, `LoginRequest`, `AcceptInviteRequest`, `TwoFAVerifyRequest` |
| `helpers.py` | Shared helpers: DuckDB queries, config loading, service health, logging (868 lines) | `get_project_root()`, `load_sources_config()`, `get_duckdb_path()`, `get_dbt_models()`, `mask_sensitive_config()`, `get_source_freshness()`, `append_log_entry()`, `load_all_logs()`, `check_service_status_async()`, `get_platform_health_data()`, `get_source_status_data()` |
| `uvicorn_masked.py` | Entry point of the background web server `dango start` runs (`python -m dango.web.uvicorn_masked dango.web.app:app ...`, output in `.dango/web.log`): masks the project's secrets in its standard streams (`utils/log_redaction.redact_standard_streams`, project from `DANGO_PROJECT_ROOT`), then runs uvicorn's own command line. Its name contains `uvicorn` because `dango stop`/`start` find the server by `uvicorn` and `dango.web.app` in the command line | `main()` |
| `proxy_client.py` | Factory for the shared Metabase proxy HTTP client and a cookie policy so long-lived clients never store or send cookies; every `app.state.http_client` goes through it | `make_proxy_client()`, `forbid_cookies()`, `NoCookiesPolicy` |
| `health_probe.py` | Bounded, cached Metabase/Docker probes and the `BasicHealth` model behind the public `GET /api/health` (single probe in flight, 5 s / 15 s cache, an expired state is re-probed and waited for up to the 0.75 s response budget, then the last known state (if under 60 s old) is reported while the probe finishes in the background, Metabase body read capped at 4 KB, fixed state words only) | `collect_health()`, `BasicHealth` |
| `__init__.py` | Public exports | `app` module |
| `middleware/auth.py` | Session/API key auth + CSRF check on every HTTP request; Marimo proxy state-changing requests get an Origin-vs-Host check instead of the CSRF header; WebSocket handshakes get an Origin-vs-Host check plus the same credential check (close 1008) and hand the open connection a `ws_revalidate` callable for later re-checks (same validation, no activity side effects). Fails closed on an unreadable `auth.yml`, and keeps sign-in on when `auth.db` exists and the file has no usable `enabled` value or is missing (~499 lines) | `AuthMiddleware`, `is_secure_request()`, `COOKIE_NAME` |
| `middleware/enrollment.py` | Enrollment-only sessions (`auth.require_2fa`, TOTP not set up): the few routes such a partial session may reach, and its lookup | `enrollment_allows()`, `enrollment_user()`, `ENROLLMENT_PAGE` |
| `middleware/responses.py` | The ASGI responses `AuthMiddleware` sends itself (401/403/503 JSON, login redirect), moved out of `middleware/auth.py` | `make_401_json()`, `make_403_json()`, `make_503_json()`, `make_redirect_response()` |
| `source_file_guard.py` | Decides which files `DELETE /api/sources/{name}/csv-files` may remove (source input files only; never the warehouse, sidecars or `.dango` state). A link is removed itself, never its target; a path through a linked folder or junction below the source folder is refused. `DeletableFile.key` is the file's path below the source folder, the key the loader gave its rows and records (`ingestion/file_keys.py`); `records_of_file()` finds records of the same directory entry however their path was written (records without a key while the source has no table) | `check_deletable_source_file()`, `DeletableFile`, `records_of_file()` |
| `middleware/cors.py` | CORS with credentials only for an explicit origin allowlist: the cloud origin, or in local mode Dango's own loopback origins (`localhost`, `127.0.0.1`, `[::1]`) on the port the request's `Host` used; never a wildcard; no `Origin` header passes through | `CredentialedCORSMiddleware`, `own_origins()` |
| `middleware/origin.py` | Origin-vs-Host same-origin check (WebSocket path) and the local-request check for auth-disabled mode (loopback TCP peer + local Host + same-origin) | `is_same_origin()`, `is_local_request()` |
| `middleware/rate_limit.py` | Rate limiting (login 10/min, API 200/min, localhost exempt, ~235 lines) | `RateLimitMiddleware` |
| `templates/base.html` | Shared Jinja2 layout: head (compiled Tailwind CSS), header, nav bar (9-item flat: Overview/Sources/Models/Scripts/Schedules/Catalog/Query/Dashboards/Notebooks + gear dropdown), responsive hamburger menu, footer, script blocks | Blocks: `title`, `subtitle_attrs`, `header_right`, `nav`, `content`, `footer`, `scripts` |
| `templates/error.html` | HTML error page (extends `base.html`) — status code, title, message, back/home links | Rendered by `dango_error_handler()` for browser 401/403 requests |
| `templates/dashboard.html` | Overview page (extends `base.html`) — health widget, service cards, activity log | Loads `app.js` |
| `templates/sources.html` | Sources page (extends `base.html`) — source table, sync controls, upload/detail modals | Loads `app.js` |
| `templates/models.html` | Models page (extends `base.html`) — dbt models table with run controls | Loads `app.js` |
| `templates/health.html` | Health page (extends `base.html`) — platform metrics, DuckDB capacity gauge, issues | Inline JS for health polling |
| `templates/logs.html` | Logs page (extends `base.html`) — filterable log table | Loads `logs.js` |
| `templates/login.html` | Login page — Alpine.js two-step state machine (`credentials` → `totp`) | Lockout display, recovery code toggle |
| `templates/change_password.html` | First-login password change (forced by `must_change_password` flag) | — |
| `templates/admin_users.html` | Admin user management page — invite, edit roles, deactivate | Alpine.js with modal dialogs |
| `templates/account.html` | User account settings — change password, sessions, API keys, 2FA | Alpine.js `accountPage()` component |
| `templates/invite.html` | Invite acceptance page — set password for invited users. For a link with the token after `#` it reads `location.hash` and checks it with `POST /api/auth/invite-info` before showing the form | — |
| `templates/secrets.html` | Secrets management page (env vars + OAuth credentials) | — |
| `templates/telemetry.html` | Telemetry settings page (4-provider toggle table, 1.0.8-U) | Alpine.js `telemetryPage()` component |
| `routes/__init__.py` | Package marker | — |
| `routes/auth.py` | Login/logout, password change, OAuth flows, invite accept, API key CRUD (~901 lines) | `_bridge_metabase_session()`, `_set_session_cookie()` |
| `routes/auth_2fa.py` | TOTP 2FA setup/verify/disable/recovery (~340 lines) | — |
| `routes/users.py` | Admin user CRUD: create, edit, deactivate, delete, unlock, invite (531 lines) | — |
| `routes/health.py` | `/api/health` (public, Dango's own state + coarse Metabase/Docker component states; logic in `health_probe.py`), `/api/status`, `/api/watcher/status`, `/api/health/platform` (incl. DuckDB capacity gauge, OAuth token health, credential health, component disk breakdown, cloud resource metrics, backup staleness, deployment info), `/api/deployments/history` (admin-only) | — |
| `routes/config.py` | `/api/config`, `/api/metabase-config` | — |
| `routes/sources.py` | `/api/sources`, `/api/sources/{name}/details` | — |
| `routes/sync.py` | `/api/sources/{name}/sync`, `/api/sync/trigger` (remote), `/api/sync/status/{id}` + subprocess-based `run_sync_task()` (~370 lines) | `run_sync_task()` (`rerun_if_busy=True`, passed by the upload route only: a plain sync refused as already running is run once more when the source is free) |
| `routes/logs.py` | `/api/logs`, `/api/sources/{name}/logs` | Responses pass through `utils/redact.py` (known secret values + patterns) |
| `routes/dbt.py` | `/api/dbt/models`, `/api/dbt/models/{name}/run` + dbt docs proxy (`/manifest.json`, `/catalog.json`, `/dbt-docs/*`; all need `dbt.view`, so with sign-in off only local same-origin requests reach them) | `run_dbt_model_task()` |
| `routes/upload.py` | CSV upload/list/delete + background `run_dbt_after_delete()`. The file list joins files on disk and `_dango_file_metadata` records by key (a copied or moved project lists its files as loaded). The delete holds the dbt lock, first fills and rebases the source's keys as a plain sync does (`ingestion/file_key_delete.keys_ready_for_delete()`; a refusal is 409 with its text, nothing deleted), then deletes the rows of the file's key and its records in one transaction, and only then the file; a raw table without the records table is refused (409) | `run_dbt_after_delete()` |
| `routes/websocket.py` | `ConnectionManager`, `ws_manager` singleton, `/ws` endpoint (auth in middleware; the endpoint itself closes 1008 and audit-logs `permission_denied` when there is no user and `auth_disabled` is not True, the same decision HTTP's `require_permission` makes, so a DNS-rebinding page gets nothing while sign-in is off; slot reserved before `accept()`, capped at `MAX_WS_CONNECTIONS` total and `MAX_WS_CONNECTIONS_PER_IDENTITY` per user, close 1013; a connection authenticated by a session or API key re-checks that credential every `WS_REVALIDATE_INTERVAL_SECONDS` and at once on `ws_manager.request_recheck(user_id)`, called by the logout, password, session, API key and user-admin handlers, and is closed with 1008 when it is no longer valid; a failing check keeps the connection) | `ConnectionManager`, `ws_manager`, `WS_REVALIDATE_INTERVAL_SECONDS` |
| `routes/ui.py` | `/`, `/sources`, `/models`, `/health`, `/logs`, `/api`, `/api/docs`, `/api/redoc`, `/login`, `/account`, `/admin/users`, `/invite/` (token in the fragment), `/invite/{token}` (older links), `POST /api/auth/invite-info` (email of a pending invite token; the token is posted so it is in no URL) | `templates`, `_render_template()` |
| `routes/metabase_proxy.py` | All Metabase proxy routes + SSO session state | `proxy_to_metabase()`, `get_metabase_session()` |
| `routes/metabase_cookies.py` | Reads the `metabase.SESSION` Set-Cookie (value, expiry) from a Metabase response; used to keep a local sign-in-off manual Metabase login in the browser's own cookie | `upstream_session_cookie()` |
| `routes/secrets.py` | Secrets and OAuth credential management (admin-only, .env + .dlt/secrets.toml CRUD); an unreadable `.env` (not UTF-8) answers 422 through the `DangoError` handler with a fixed message and no server path. OAuth disconnect answers 500 without an audit event when `OAuthStorage.delete()` returns False. OAuth failures are logged with `error_type` only, never `exc_info` (the message can quote `secrets.toml` or a token) | `router` |
| `routes/telemetry.py` | Telemetry status/toggle API + `/settings/telemetry` page (admin-only, 1.0.8-U) — web front-end onto the same state `dango telemetry` (CLI) controls | `router` |
| `routes/oauth_connect.py` | Web-based OAuth connect/callback for cloud deployments. `OAuthStorage.save()` returns False instead of raising; the callback must check it and redirect with `error=save_failed` without logging the connected audit event. A Google token response without a refresh token redirects with `error=no_refresh_token` and saves nothing. Only Facebook's `expires_in` is stored as the credential expiry. Every `?error=` code needs a message in `secrets.html` | `router` |
| `routes/schedules.py` | Schedule list/get, trigger, reload, localhost-only `/api/internal/scheduler/status` (public in auth middleware, guarded in handler), cancel, history, notification config/test, `/schedules` page (read-only, ~608 lines). Config mutations removed by R10-C (BUG-175) — use CLI instead. | `router` |
| `routes/notebooks.py` | Notebook management API + `/notebooks` page route (~506 lines) | `router` |
| `routes/scripts.py` | Script list page and log viewer page routes | `router` |
| `routes/scripts_api.py` | Script API endpoints: list, run, cancel, history | `router` |
| `routes/scripts_helpers.py` | Script discovery, path validation, history, audit helpers. `_discover_scripts()` attaches each script's effective `timeout_seconds` (from `dango.config.scripts`, 1.0.8-BUGS-FOUND) | `_discover_scripts`, `_get_script_timeout`, `_validate_script_path`, `_load_history`, `_append_history` |
| `routes/catalog.py` | Data catalog: columns, profiling, lineage, impact, model list/detail, search (~1338 lines) | `router` |
| `routes/governance.py` | Schema drift + PII results API (~203 lines) | `router` |
| `routes/monitoring.py` | Monitor results API (`/api/monitoring`, `/api/monitoring/run`, `/api/monitoring/history`), dbt test results. Page route removed in R12-M2 (test/freshness moved to catalog). Backward-compat `/api/insights*` redirects removed in M2 cloud fix. | `router` |
| `routes/ai.py` | Agent/AI interface: /api/catalog/summary, /api/tools (~496 lines) | `router` |
| `routes/query.py` | Ad-hoc SQL query execution against DuckDB on the locked connection from `utils/query_connection.py` (no file/URL/extension access, configuration locked; 30s timeout, 10k row limit, `api.query_memory_limit` default 1GB, ~305 lines) | `router` |
| `routes/initial_sync.py` | Initial data sync after first deploy (`/start`: deploy token or admin session; `/status` needs `health.view`; `/skip-source`, `/cancel` need `platform.manage`). Each source syncs in a sync subprocess (execution row `initial_sync`) under the web limit, like `run_sync_task()` | `router` |
| `templates/schedules.html` | Schedule management page (extends `base.html`) — table, modals, WebSocket | Alpine.js `schedulesPage()` component |
| `templates/notebooks.html` | Notebook management page (extends `base.html`) — table, create/delete modals, locking | Alpine.js `notebooksPage()` component |
| `templates/scripts.html` | Script management page (extends `base.html`) — table, run/cancel buttons, log links, WebSocket | Alpine.js `scriptsPage()` component |
| `templates/script_log.html` | Script run log viewer page (extends `base.html`) — stdout/stderr display with metadata | — |
| `templates/catalog.html` | Data catalog page (extends `base.html`) — model browser, search, detail view, code view, profiling, lineage (929 lines) | Alpine.js `catalogPage()` component |
| `templates/monitoring.html` | **Unused** — retained for potential future use. Page route removed in R12-M2 (test/freshness moved to catalog). API endpoints in `routes/monitoring.py` still active. | Alpine.js `monitoringPage()` component |
| `static/` | CSS and JS assets (`css/tailwind.min.css` (compiled), `css/main.css`, `css/catalog.css`, `css/input.css` (Tailwind source), `js/app.js`, `js/logs.js`, `js/lineage.js`, `js/catalog.js`) | — |

## Architecture

```
                    ┌─────────────────┐
                    │     app.py      │
                    │  create_app()   │
                    └────────┬────────┘
                             │ registers
            ┌────────────────┼────────────────┐
            ▼                ▼                ▼
    ┌──────────────┐  ┌────────────┐  ┌──────────────┐
    │  middleware/  │  │  routes/*  │  │  templates/  │
    │  auth.py     │  │  (routers) │  │  (Jinja2)    │
    │  rate_limit  │  └─────┬──────┘  └──────────────┘
    └──────────────┘        │ imports
                    ┌───────┼───────┐
                    ▼       ▼       ▼
              helpers.py models.py dango.auth/
```

**Middleware layer:** Every request passes through `middleware/auth.py` (session/API key validation, CSRF check) and `middleware/rate_limit.py` before reaching route handlers. The middleware sets `request.state.user`, `request.state.auth_method` and `request.state.auth_disabled` (True only when `auth.yml` was read successfully as disabled on a non-cloud process and the request is local: loopback peer, local Host, same-origin) for downstream use.

**Frontend approach (ADR-007):** Alpine.js for new page interactivity + Jinja2 base templates for shared layout. Existing pages use vanilla JS. See `docs/decisions/ADR-007-frontend-approach.md`.

**`login.html` state machine:** The login page uses an Alpine.js two-step state machine. Step 1 (`credentials`): email + password form. On success with `requires_2fa`, transitions to Step 2 (`totp`): TOTP code entry with recovery code toggle. Lockout state displays remaining time. All API calls include `X-Requested-With` header for CSRF.

**Router registration order matters:** Dango API routers are registered first in `app.py`, then proxy routers. Catch-all routes like `/metabase/{path:path}` must be last to avoid shadowing Dango API endpoints.

**Circular import prevention:** `helpers.py` uses a lazy import (`from dango.web.app import app`) inside `get_project_root()` to avoid circular imports at module load time. This is safe because `app = create_app()` executes before any router imports.

## Key Conventions

- **`{{ data | tojson }}` never `{{ json_string | safe }}`** in Jinja2 templates. `| safe` disables HTML escaping and creates XSS vulnerabilities. `| tojson` safely serializes Python objects to JSON with proper escaping.
- **Health endpoint integration checklist:** When adding status data to `/api/health/platform`: (1) add data to the result dict, (2) contribute to the warnings list so it affects overall status, (3) place the warning append before the `if critical_issues:` / `elif warnings:` block. Missing step 2 means silent failures.
- **FastAPI route ordering:** Literal routes (e.g., `/api/schedules/history/recent`) must be registered BEFORE parameterized routes (e.g., `/api/schedules/{name}/history`), or FastAPI captures the literal segment as the path parameter.
- **Manual body parsing needs try/except:** `await request.json()` + `Model(**body)` bypasses FastAPI's built-in validation handler. Wrap in try/except to return proper 422 responses.
- **Every admin endpoint must call `log_auth_event()`** from `dango.auth.audit` — this is a mandatory checklist item for audit compliance.
- **BackgroundTasks run synchronously in TestClient:** Starlette's `TestClient` executes `background_tasks.add_task(fn, ...)` before returning the response. Mock the background function at the route module level (e.g., `@patch("dango.web.routes.sync._run_manual_sync")`).
- **TOCTOU in validate-then-background-execute:** Endpoints that validate inputs then launch background tasks must re-validate inside the background function. State can change between validation and execution — add explicit guards.
- **Rename-via-PUT guard:** Any CRUD API where the resource name is in both URL path and request body must check `body.name != url_name → 400`. Without this, renames silently orphan related records (e.g., execution history keyed by schedule name).
- **`load_sources_config()` patching:** `load_sources_config()` in `helpers.py` internally calls `get_project_root()`. Patching `get_project_root` at the route module level doesn't reach the call inside `load_sources_config()`. Patch `load_sources_config` directly at the route module level instead.
- **Alpine.js object reactivity:** Proxy doesn't track `delete obj[key]` or direct property mutation. Must use object spread reassignment (`this.obj = {...updated}`) for reactive updates. Arrays with `.push()`/`.splice()` work fine; objects do not.
- **`routes/sync.py` uses subprocess model (R10-N):** Syncs run in a subprocess via `sync_process.py` — the web server process never holds the DuckDB write lock. `run_sync_task()` launches subprocess + polls status file. A sync started here (Sources page, `/api/sync/trigger`) is stopped after `sync_deadline.WEB_SYNC_LIMIT_MINUTES` (60) with everything it started, and its row and history are closed with a message naming the limit (`sync_deadline.finish_if_timed_out()`). The first sync after deploy (`routes/initial_sync.py`) runs the same way, under the same limit.
- **Target table cells via `data-column` attributes, not `nth-child()`.** Positional selectors silently break when column order changes. See `renderDbtModelsTable()` / `updateDbtModelStatus()` in app.js. (The Sources table uses the equivalent `data-col` attribute.)
- **Sync history badges go through `syncStatusBadge()`** in app.js (popup and source detail table): `success`, `partial` and `interrupted` have their own labels; anything else is a failure. Add a new status there.
- **A full refresh started from the web asks first.** `triggerFullRefresh()` in app.js shows a `confirm()` saying that rows the source can no longer return are lost; any new control that starts a full refresh goes through it.
- **Possible-duplicates warning:** `SourceStatus.possible_duplicates` / `possible_duplicates_message`, and the same keys in `/api/sources/{name}/details`, come from `helpers.possible_duplicates_of()` (the saved warning in `utils/possible_duplicates.py`); a source with one also gets `needs_attention`. The source detail modal shows the message in `#detail-duplicates-alert` using `textContent` only.
- **Sync history error text is stored under `error_message`** (not `error`); `load_sync_history()` returns it already redacted. A `staging_error` (data loaded, staging models not generated) is shown in a yellow row of the source detail history (`renderSourceHistory()`), escaped with `escapeHtml()`.

## Sort/Filter Patterns

All data tables support column sorting and text filtering, with state persisted to localStorage.

### Architecture

**Vanilla JS (Sources, Models pages):**
- Sort/filter state in global variables: `sourceSortColumn`, `sourceSortDirection`, `sourceFilterText` (model equivalents with `model*` prefix)
- `applySourcesSort()` / `applyModelsSort()` sort before render; computed columns (Status) use numeric order functions
- `applySourcesFilter()` / `applyModelsFilter()` filter by case-insensitive substring match
- Column headers get `data-sort-key` attributes; event delegation on `<thead>` handles clicks (cycle asc→desc→name-ascending)
- `updateSourcesSortArrows()` / `updateModelsSortArrows()` refresh ▲/▼ indicators after each render
- Filter input + clear button are outside `overflow-x-auto` for horizontal scroll visibility
- See `app.js`: `renderSourcesTable()`, `renderDbtModelsTable()`

**Alpine.js (Schedules, Catalog, Scripts pages):**
- Sort/filter state as reactive properties on the component object
- Sorted/filtered data via computed getter (e.g., `sortedSchedules`, `sortedFilteredItems`, `sortedScripts`)
- localStorage read on init, written via `$watch` (filter) or in `toggleSort()` method (sort)
- Template `x-for` iterates the computed getter, not the raw data array
- Column header `@click` handlers call `toggleSort(col)` with `x-if` for arrow rendering

### localStorage Keys

| Page | Sort Column | Sort Direction | Filter |
|------|------------|---------------|--------|
| Sources | `dango-sources-sort-column` | `dango-sources-sort-direction` | `dango-sources-filter` |
| Models | `dango-models-sort-column` | `dango-models-sort-direction` | `dango-models-filter` |
| Schedules | `dango-schedules-sort-column` | `dango-schedules-sort-direction` | `dango-schedules-filter` |
| Catalog | `dango-catalog-sort-column` | `dango-catalog-sort-direction` | (not filtered) |
| Scripts | `dango-scripts-sort-column` | `dango-scripts-sort-direction` | `dango-scripts-filter` |

### Sort Behavior
- Default sort is name ascending on first load (no saved preference). Click cycles: asc → desc → name-ascending (third click returns to name ascending).
- Missing (null/undefined) values always sort last
- String comparison is case-insensitive (`localeCompare`); numeric values compare as numbers
- Computed columns (Status) use a numeric order function (0=active, 10=success, 20=failed, etc.)
- Sort arrows (▲/▼) appear on the active sort column only

### Filter Behavior
- Case-insensitive substring match across relevant text fields (name, type for sources; name, schema, materialization for models; name, type, cron for schedules; name for scripts)
- Clear button visible only when filter text is present
- Filter input placed outside `overflow-x-auto` container
- Empty filter shows all items; filtered-empty state shows "No X match 'query'" message

## Adding a New Page

1. **Create a template** in `templates/` extending `base.html`:
   ```html
   {% extends "base.html" %}

   {% block title %}My Page - Dango{% endblock %}

   {% block content %}
       <main class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6 sm:py-8">
           <div x-data="myPage()" x-init="init()">
               <template x-for="item in items" :key="item.id">
                   <div x-text="item.name"></div>
               </template>
           </div>
       </main>
   {% endblock %}

   {% block scripts %}
       <script>
           function myPage() {
               return {
                   items: [],
                   async init() {
                       const response = await fetch('/api/my-endpoint');
                       this.items = await response.json();
                   }
               }
           }
       </script>
   {% endblock %}
   ```

2. **Add a route handler** in `routes/ui.py`:
   ```python
   @router.get("/my-page")
   async def my_page(request: Request):
       """Serve the my page UI."""
       return _render_template(
           request,
           "my_page.html",
           {
               "version": dango.__version__,
               "current_page": "my-page",
               "subtitle": "My Page",
           },
       )
   ```

3. **Use Alpine.js** (`x-data`, `x-init`, `x-for`, `x-if`, `x-text`, `x-bind`) for reactive state. Keep API calls in the Alpine component or a separate JS file for complex pages.

4. **Template blocks available in `base.html`:**
   - `title` — page title in `<title>` tag
   - `subtitle_attrs` — HTML attributes for subtitle `<p>` tag (override to add `id` etc.)
   - `header_right` — content in header right side (e.g., connection status indicator)
   - `nav` — full nav bar (override with empty block to suppress nav, e.g. login/invite pages)
   - `content` — main page body
   - `footer` — override to customize footer (default shows version + links)
   - `scripts` — page-specific JavaScript (loaded at end of `<body>`)

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Add a new page | Create template in `templates/`, add route in `routes/ui.py` | Manual: `dango web dev` |
| Add a new API endpoint | Create/modify route file in `routes/`, register router in `app.py` | `pytest tests/unit/test_web_imports.py` |
| Add a new Metabase proxy path | `routes/metabase_proxy.py` | Manual: `dango web dev` |
| Add a new response model | `models.py` | `pytest tests/unit/test_web_imports.py` |
| Add a new helper function | `helpers.py` | Unit test for the new function |
| Modify WebSocket broadcast format | `routes/websocket.py` (`ConnectionManager.broadcast()`) | Manual: observe WebSocket messages in browser |
| Add new dbt docs proxy paths | `routes/dbt.py` (bottom section) | Manual: open `/dbt-docs` in browser |
| Change shared layout (header, nav, footer) | `templates/base.html` | Manual: check all pages |
| Rebuild Tailwind CSS after template changes | Run `make css-build` from repo root | Check `static/css/tailwind.min.css` is updated |
| Watch Tailwind during development | Run `make css` from repo root | Auto-rebuilds on template/JS changes |

## Dependencies

**Imports from:**
- `dango.auth/` — session validation, permission checking, audit logging, user models, Metabase bridge
- `dango.config/` — `ConfigLoader`, `load_config` (for project config, platform settings)
- `dango.ingestion/` — `run_sync` (triggered by sync endpoint)
- `dango.transformation/` — `run_dbt_models` (triggered by upload delete)
- `dango.visualization/` — `sync_metabase_schema`, `refresh_metabase_connection` (after sync/dbt runs)
- `dango.utils/` — `DbtLock`, `DbtLockError`, `activity_log`, `sync_history`, `db_health`, `dbt_status`
- `dango.oauth/` — `OAuthStorage` (for OAuth token health in `/api/health/platform`)
- `dango.platform/` — `platform.watcher_lifecycle.get_watcher_status` (for watcher status endpoint)
- `dango.notebooks/` — locking, manager, snapshot (notebook management endpoints)
- `dango.governance/` — drift history, PII findings (governance API endpoints)
- `dango.analysis/` — metric results, run analysis (insights API endpoints)

**Used by:**
- `dango/cli/commands/web.py` — imports `from dango.web import app` to run uvicorn

## Testing

- **Unit:** `pytest tests/unit/test_web_imports.py` — verifies all modules import cleanly and routes are registered
- **Auth unit tests:** `pytest tests/unit/test_web_auth*.py tests/unit/test_web_users*.py tests/unit/test_auth_middleware*.py`
- **Integration:** `pytest tests/integration/` — full auth flows with real database
- **Manual:** `dango web dev` in a dango project directory, then browse `http://localhost:8800`

## Don't Modify

| File/Path | Reason |
|-----------|--------|
| `static/` | CSS/JS assets; changes here require frontend knowledge |
| Metabase proxy paths in `routes/metabase_proxy.py` | Metabase client-side code depends on these exact paths |
| dbt docs proxy paths in `routes/dbt.py` | dbt docs JavaScript loads assets via absolute paths |
| Router registration order in `app.py` | Proxy catch-all routes must be registered last |
| `middleware/auth.py` CSRF check logic | Security-critical; changes need security review |
