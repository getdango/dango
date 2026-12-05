# visualization/

## Purpose

Integrates with Metabase for dashboard provisioning, auto-setup, schema synchronization, and git-based dashboard export/import.

## Files

| File | Purpose | Key Functions/Classes |
|------|---------|----------------------|
| `__init__.py` | Public exports | `provision_dashboard` |
| `metabase.py` | Metabase auto-setup, DuckDB connection, schema sync | `MetabaseProvisioner`, `setup_metabase`, `sync_metabase_schema`, `refresh_metabase_connection`, `set_metabase_telemetry`, `get_metabase_telemetry_state` |
| `dashboard_manager.py` | YAML-based dashboard/question export and import with rollback | `DashboardManager`, `import_dashboards` |
| `collection_repair.py` | Pure planner: full-path collection matching, canonical choice, archive-only repair of empty duplicates (no HTTP except via the `CollectionApi` protocol) | `normalize_export`, `index_live`, `select_canonical`, `plan_steps`, `repair_and_map`, `RepairResult` |
| `metabase_connection_lock.py` | Restricts Metabase's DuckDB connection to the warehouse file (`init_sql`); one-time catch-up for existing connections, marker `.dango/state/metabase_duckdb_lock_applied`, attempts file `metabase_duckdb_lock_attempts` | `locked_duckdb_details`, `apply_lock_catchup`, `catchup_pending` |
| `collection_repair_api.py` | Metabase collection HTTP adapter and atomic report `.dango/state/metabase_collection_repair.json` | `RequestsCollectionApi`, `write_report` |

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Change Metabase auto-setup behavior | `metabase.py` (`setup_metabase`) | Manual: `dango start` on fresh project |
| Add a new pipeline health query | `metabase.py` (`DASHBOARD_QUERIES` dict) | Manual: `dango metabase provision` |
| Change dashboard export format | `dashboard_manager.py` (`card_to_yaml`, `dashboard_to_yaml`) | Manual: `dango metabase export` |
| Change schema visibility rules | `metabase.py` (`sync_metabase_schema`) | Manual: `dango metabase sync` |

## Dependencies

**Imports from:**
- Mostly isolated (uses `requests` to call Metabase API and resolves administrator
  credentials through `dango.security.metabase_config` at runtime), with one exception:
  `metabase.py`'s Site URL
  handling (1.0.8-W — `_should_apply_local_site_url()`, `_apply_metabase_site_url_catchup()`)
  lazy-imports `dango.config.ConfigLoader`, `dango.config.helpers.is_cloud_mode`, and
  `dango.platform.local.network.NetworkConfig` to check deployment topology (cloud mode,
  local shared-nginx registration) before writing a `localhost:{port}`-based Metabase Site
  URL — all Level 0–2 imports, consistent with this module's Level 2 position in the
  dependency hierarchy.
- `DASHBOARD_QUERIES`' SQL (not Python imports) reads the `_dango_meta` schema tables written by `dango.utils.pipeline_health.materialize_pipeline_health()` (1.0.8-DASH-1) — `cli/commands/dashboard.py` calls that function (and `refresh_metabase_connection()`, below) before provisioning, not this module.
- `sync_history.rows_processed` is the size of the tables a sync loaded, not the rows it added: never sum it over syncs or days. Card SQL is stored in Metabase when provisioned, so a changed query does not reach dashboards that already exist.
- Metabase metadata and administrator credentials are accessed through
  `dango.security.metabase_config`. Callers must not write `admin.password` back to
  `.dango/metabase.yml`; lifecycle migration owns deleting legacy password fields after
  rotation succeeds.

**Used by:**
- `dango/cli/main.py` — Metabase CLI commands (`dango metabase setup/sync/export/import/provision/refresh`)
- `dango/ingestion/dlt_runner.py` — `sync_metabase_schema`, `refresh_metabase_connection` after data syncs
- `dango/web/app.py` — `sync_metabase_schema`, `refresh_metabase_connection` via API endpoints
- `dango/web/routes/telemetry.py`, `dango/cli/commands/telemetry.py` — `set_metabase_telemetry`, `get_metabase_telemetry_state` (1.0.8-U unified telemetry control, CLI + web front-ends)

## Testing

- **Integration:** None yet (will be `tests/integration/test_visualization.py`)
- **Manual:** `dango start` then `dango metabase export` / `dango metabase import`

## Don't Modify

| File | Reason |
|------|--------|
| `metabase.py` Metabase API response handling | Tied to Metabase REST API format; changes must match Metabase version expectations |
| `metabase.py` `DASHBOARD_QUERIES` SQL | Pre-defined queries reference internal dango table schemas (`_dango_*`, `_dlt_*`); changes must match warehouse schema |
| `dashboard_manager.py` YAML serialization format | Exported YAML files may be committed to user git repos; format changes break existing exports |
