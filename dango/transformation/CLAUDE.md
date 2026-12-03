# transformation/

## Purpose

Integrates with dbt for data transformation, including auto-generation of staging models from ingested data sources with deduplication strategy mapping.

## Files

| File | Purpose | Key Functions/Classes |
|------|---------|----------------------|
| `__init__.py` | dbt CLI execution functions | `run_dbt_models`, `run_dbt_snapshots`, `generate_dbt_docs`, `_get_dbt_executable`, `_dbt_telemetry_env` |
| `generator.py` | Auto-generates dbt staging models from data sources | `DbtModelGenerator`, `generate_staging_models` |
| `model_service.py` | Non-interactive create/update/remove of dbt models (naming, lineage validation, SQL rendering, `dbt parse` gate with rollback, `DbtLock`-guarded table drop); used by the model wizard, `dango model remove`, and MCP model tools | `create_model`, `update_model`, `remove_model`, `validate_model_sql`, `render_model_sql`, `extract_refs`, `find_model`, `list_models`, `parse_project`, `ModelServiceError` |
| `model_common.py` | Shared types (`ModelServiceError`, `ModelChangeResult`), naming normalisation and recursive model lookup | `normalize_model_name`, `find_model`, `list_models` |
| `model_sql.py` | `ref()`/`source()` extraction, lineage validation, SQL file rendering | `extract_refs`, `validate_model_sql`, `render_model_sql` |
| `model_docs.py` | schema.yml helpers that preserve every other key (tests, config, other models, top-level keys) | `locate_model_docs`, `upsert_model_docs`, `remove_model_docs`, `resolve_docs_path` |
| `artifacts.py` | Pure pinned dbt JSON parser; contained `invocation.json` byte bindings, opaque diagnostic preservation and supplied support inventory | `parse_artifacts`, public build record exports |
| `executor.py` | Managed captured-input build slice and owned POSIX process port; native smoke qualifies the recipe | `CandidateExecutor`, `ProcessPort`, `ProcessResult` |
| `executor_records.py` | Strict runtime/pending snapshots, operation locks and post-exit binding | `ExecutorServices`, `InstalledRuntime`, `PendingExecution` |
| `executor_prepare.py` | Canonical admission, pins, committed source, private profiles/catalogs and captured native state | Internal executor preparation |
| `artifact_records.py` | Strict immutable build plan/invocation/artifact/outcome records; internal definitions re-exported by artifacts.py | `BuildPlan`, `ArtifactEvidence`, `InvocationBinding`, `NodeOutcome`, `SupportFeature`, `ArtifactSet`, `BuildReceipt`, `ArtifactError` |
| `build_finalize.py` | Shared post-`dbt build` steps and run_results summary; used by `dango run` and MCP `run_transform`. Model status always; schema.yml sync (nested models) + Metabase refresh only on success. Never raises | `finalize_dbt_build`, `summarize_run_results` |

## Common Tasks

| To... | Modify... | Test with... |
|-------|-----------|--------------|
| Change managed executor foundations | `executor.py`, `executor_records.py`, `executor_prepare.py` | `pytest tests/unit/test_dbt2_executor.py tests/integration/test_dbt2_process.py -q` (local POSIX process cases are integration; no native warehouse) |
| Change pinned artifact parsing or strict build outcomes | `artifacts.py`, `artifact_records.py` | `pytest tests/unit/test_dbt2_artifacts.py tests/unit/test_dbt2_records.py -m unit` |
| Change dbt run behavior | `__init__.py` (`run_dbt_models`) | Manual: `dango run` |
| Change dbt telemetry opt-out env injection | `__init__.py` (`_dbt_telemetry_env`) | `pytest tests/unit/test_telemetry_unified.py` |
| Add a new dedup strategy mapping | `generator.py` (`CSV_TO_DBT_STRATEGY_MAP`) | Manual: `dango generate` with source using new strategy |
| Change generated model SQL | `generator.py` + `dango/templates/dbt/staging_model.sql.j2` | Manual: `dango generate` and inspect output |
| Change sources.yml generation | `generator.py` (`generate_sources_yml`) | Manual: `dango generate` and inspect `dbt/models/staging/` |

## Dependencies

**Imports from:**
- `dango/config/models.py` — `DataSource`, `SourceType`, `DeduplicationStrategy`
- `dango/utils/dbt_status.py` — `update_model_status` (lazy import in `run_dbt_models` and `build_finalize.py`)
- `dango/cli/schema_manager.py`, `dango/visualization/metabase.py` — lazy imports in `build_finalize.py`

**Used by:**
- `dango/cli/commands/transform.py` (`dango run`) and `dango/cli/commands/mcp_operations.py` (`run_transform`) — `finalize_dbt_build`, `summarize_run_results`
- `dango/cli/main.py` — `DbtModelGenerator` for `dango generate` command
- `dango/cli/commands/snapshot.py` — `run_dbt_snapshots` for `dango snapshot run`
- `dango/ingestion/dlt_runner.py` — `DbtModelGenerator`, `run_dbt_models`, `generate_dbt_docs` for post-sync auto-transform
- `dango/web/app.py` — `run_dbt_models` via API endpoint
- `dango/platform/watcher_runner.py` — `generate_dbt_docs` for watch-triggered doc generation
- `_dbt_telemetry_env()` specifically is also imported directly by every other dbt-invoking `subprocess.run` call site outside this module, so the dbt telemetry opt-out (`dango telemetry off --provider dbt`) covers all of them, not just the three functions above: `dango/cli/commands/transform.py` (`dango run`, `dango docs`), `dango/platform/local/watcher_runner.py` (`run_dbt_command`, file-watcher-triggered), `dango/web/routes/dbt.py` (`run_dbt_model_task`, web UI model run), `dango/cli/commands/dev.py` (`_run_dev_dbt`), `dango/cli/init.py` (`_generate_dbt_docs`), `dango/transformation/model_service.py` (`parse_project`, also used by `dango/cli/model_wizard.py`), `dango/cli/validate.py` (`_validate_dbt_models`)

## Testing

- **Artifact contracts:** `tests/unit/test_dbt2_artifacts.py`, `tests/unit/test_dbt2_records.py`; original-byte fixtures and provenance in `tests/fixtures/dbt2_artifacts/`. No native process or service.
- **Other unit:** None yet (will be `tests/unit/test_transformation.py`)
- **Integration:** None yet (will be `tests/integration/test_transformation.py`)
- **Manual:** `dango generate` then `dango run` in a dango project directory

## Don't Modify

| File | Reason |
|------|--------|
| `generator.py` dedup strategy mappings (`CSV_TO_DBT_STRATEGY_MAP`, `DBT_TEMPLATE_STRATEGIES`) | Maps config dedup strategies to dbt SQL patterns; changes must be coordinated with `config/models.py` `DeduplicationStrategy` enum |
| Jinja2 templates in `dango/templates/dbt/` | Templates define generated model SQL syntax; changes cascade to all auto-generated models |

## Managed executor binding and next join

The first managed slice implements build only. Native parse creates an authentic manifest
without warehouse credentials; exact builtin macros, supplied support inventory and native DAG
closure must pass before the checked allocator scope exposes private output/captured profiles.
Explicit captured state and favor-state prevent implicit live upstream selection. The native
350-after-live360 smoke remains the behavior gate; source/local checks cannot accept it.
Snapshot/docs and remaining lifecycle/mode qualification follow that verified smoke.

`CandidateExecutor(project_root,bundle_resolver,process_port,*,execution_services=None,
runtime_resolver=None)` requires trusted existing WorkspaceService/InputCaptureService and
THE SAME CatalogAllocator. Missing services/runtime safely refuse. The finite development
fixture route is trusted constructor configuration; request data cannot promote a candidate.
The BundleProfile import is a narrow pure-contract dependency, with no platform startup import.
Executor code owns preparation and never resolves a SecretRef without the allocator's current
scope/access/root/native checks. The private adapter couples to those exact allocator methods;
service/pin calls precede held allocator scopes, which are deduplicated/ordered. Secret values
remain private. This is neither server authentication nor hostile-same-OS-user isolation.

The admitted operation is transformation.run_candidate with full strict JSON payload keys
plan/workspace/inputs. Exact current service snapshots and code/plan hashes are revalidated.
The controlled committed source protocol uses dbt/A and dbt/B in the SAME workspace code
commit; each plan binds definition_revision and distinct canonical hash. Whole committed
inventories are staged privately, never an uncommitted override. Native input/capture bytes
are immutable; only private definition A/B changes. Build pins belong to the original build
operation; original capture pins are never released. Unknown exit retains recovery and pins.
Prelaunch pending intent is distinct from final invocation.json, whose actual native UUID,
OS-observed signed-integer wait exit and exact byte hashes exist only after confirmed exit.
`inspect_project_inventory` is pure supplied-byte inspection, not source completeness/authentication.
The view admission amendment still requires actual fresh native view proof.

Planned T06C follow-up preserves existing facade names, positional arguments and tuple[bool,str]
results for run_dbt_models/run_dbt_snapshots/generate_dbt_docs and _dbt_telemetry_env. Managed
routing adds keyword-only operation_context:OperationContext|None=None,
build_plan:BuildPlan|None=None,workspace:Workspace|None=None,inputs:InputSet|None=None;
all four are required together. T06C supplies real executor dependencies and exposes its
owned cancellation handle; T09C owns authenticated server/current-grant wiring. No facade
routing is implemented here, and no PATH/production/default/BI refresh fallback is allowed.

The executor-local pending format retains canonical `inputs_json`, with defensive `inputs`
decoding and full original operation-payload digest checks on construction/save/load; this
changes no storage InputSet schema. Exact Git reads disable replacement refs and inherited
Git repository/object/config overrides per invocation. Installed-file admission uses
nonblocking/no-follow open before regular-file inspection, including FIFO refusal. These
foundation regressions are local controls, not native runtime or completed executor proof.
The process port centralizes nonblocking OS wait-status collection under the same registry
lock as TERM/KILL eligibility and identity/signalling. Sleeping waits occur outside that lock.
Reaped/lost/uncertain ownership never authorizes escalation; known exit still requires group
absence before cleanup. Port-owned children must not be reaped by external waiters.

## Captured-input executor smoke

The same twelve task paths now use the pinned conventional Linux SCM client rather than
custom host RootDirectory/Git/ELF harvesting. `executor_host.py` is the task-private ordinary
client/350 fixture oracle (its historical name is retained); dependency direction remains
entrypoint → helper/cases. Collection is inert. Historical host/component failures remain
head-bound and are never relabelled as build acceptance.

`native_executor.py` retains exact30-artifact acquisition, active bounded bootstrap command
capture, strict installed-byte binding, guarded current-source import/SQLite bootstrap and
durable allowlisted export. One installed site is populated in an ordinary network-none
bootstrap client. The smoke client reuses that site, ADBC and committed A/B source RO; tools
and repository source are RO, only private task work is RW. It joins only the owned PG
loopback namespace, with UID501:20, no caps/new privileges, no host credentials/daemon mount.
Actual Git/ABI, mount/resource/denied-write/egress behavior must be observed on Linux.

The workflow binds the exact SCM amd64 digest and config identity and measures image-store
representation, cold owned peak and remaining-reservation headroom before/during acquisition.
It retains the approved aggregate cgroup, owned lifetime lock and cleanup boundaries. Failed
export or unknown cleanup retains the sole backing; file/directory sync precedes destruction.
The plain image label is not actor authorization or a hostile-same-UID sandbox.

The tiny fixture commits A/B together and uses model metadata naming the captured relation
IDs. The executor derives the state manifest from its own native parse and joins those IDs
to the current InputSet's original schema/table bindings; callers supply no production profile
or unchecked state. The smoke requires exact middle350/finance7 and last357 rows, live360,
unrelated unbuilt, actual native UUID/exit/byte bindings and service/lifetime cleanup.
`expansion_gate` reparses those actual bound artifacts and literal smoke outputs before any
remaining matrix route can run. No caller-ready flag or narrative enables expansion. This
phase defines no broader matrix runner and makes no native pass until observed.
