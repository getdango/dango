"""dango/cli/commands/mcp_server.py

MCP server for Dango. Exposes Dango operations as typed tools for LLM agents.

Architecture: local stdio only. Spawned by LLM client config — users never
call `dango mcp` directly. Users run `dango mcp setup` once to configure
their LLM client.

Session E: read tools + setup
Session F: mutation tools (create_source, add_schedule, run_sync, run_transform; models: mcp_models.py)
  (add_schedule moved to mcp_schedules.py in 1.0.10-M1, alongside the other schedule tools)

CRITICAL: all *dango.* imports that touch real project/database/config state
are lazy (inside function bodies), never at module top level. The MCP server
communicates over stdio — any stray stdout write (a stray `print()`, an
eagerly-imported module that logs to stdout at import time, etc.) corrupts
the JSON-RPC protocol. Keep it that way. The one exception is the top-level
`from dango.cli.commands.mcp_helpers import ...` below: mcp_helpers.py itself
does zero dango.* imports at its own module level (stdlib only; all real
dango.* work stays lazy inside its function bodies), so importing it eagerly
here is inert and doesn't reintroduce the risk this rule guards against.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import click

from dango.cli.commands.mcp_helpers import (
    _connect_readonly_with_retry,
    _execute_query_on_connection,
    _get_project_root,
    _get_query_timeout_seconds,
    _infer_layer,
    _safe_error,
    _validate_select_only,
    fastmcp_without_dotenv,
)
from dango.utils.duckdb_lock_text import describe_error

# fastmcp reads ./.env when it is imported; a stray non-UTF-8 file there must not break
# every `dango` command (see fastmcp_without_dotenv).
with fastmcp_without_dotenv():
    from fastmcp import FastMCP

mcp = FastMCP(
    "dango",
    instructions=(
        "Dango is a data platform for small teams: dlt ingestion, a DuckDB warehouse, dbt "
        "transformation and Metabase dashboards. Prefer these tools over editing project "
        "files directly; they validate inputs. "
        "For CSV, JSON or Parquet files use source_type local_files (the legacy csv type is "
        "not supported) and give file_path. "
        "Typical order: list_sources / list_source_types, get_source_setup_schema, "
        "create_source, run_sync, run_transform, then get_table_schema, query or list_models "
        "to inspect. Models: create_model, validate_model, update_model. Schedules: the "
        "*_schedule tools. Docs: docs_coverage, update_model, update_source_table_docs. "
        "Diagnosis: run_doctor, get_logs, get_sync_history, get_platform_status. "
        "Secrets: no tool accepts credentials. If a result has credentials_required, tell "
        "the user to add the values to .env themselves (relay next_steps; OAuth sources "
        "use `dango oauth <type>`); never ask them to paste secrets into the chat. "
        "validate_source's ready means configured, not that a credential works; the first "
        "run_sync is the real test. "
        "PII: query masks columns whose names match PII-flagged raw columns. This is a "
        "guardrail against accidental exposure, not a security boundary (an aliased column "
        "or an expression such as upper(email) is not masked); do not try to work around it. "
        "Remote: remote_push changes a real server. It defaults to a dry run; a real push "
        "needs dry_run=False and confirm=True, so show the user the dry-run result and get "
        "explicit approval first. Remote tools have not been verified against a live server "
        "in this release. "
        "Writes are serialized (one warehouse writer): if a result says the warehouse is "
        "busy or locked, wait and retry rather than looping."
    ),
)

# Matches web/routes/query.py's QueryRequest.sql max_length.
_MAX_QUERY_SQL_LENGTH = 102_400


# ── Read tools ────────────────────────────────────────────────────────────────


@mcp.tool()
async def list_sources() -> list[dict[str, Any]]:
    """List all configured data sources with their sync status and row counts.

    Returns a list of dicts with: name, type, enabled, last_sync, rows, status,
    possible_duplicates (tables whose rows may be loaded twice, or None) and
    possible_duplicates_message (what to check, and how to clear the warning).
    """
    project_root = _get_project_root()
    from dango.web.app import app as web_app
    from dango.web.helpers import get_source_status_data, load_sources_config

    # web/helpers.py resolves the project root via app.state.project_root
    # (normally set by lifespan() when the FastAPI server boots). The MCP
    # server never boots that app, so we set it here to reuse the same
    # status-aggregation code the web UI uses.
    web_app.state.project_root = project_root

    # This tool is a native async fastmcp tool (not a sync tool relying on
    # fastmcp's run_in_thread=True default to make asyncio.run() safe) — it
    # awaits directly on fastmcp's own event loop, same as
    # web/routes/sources.py does.
    sources_config = await asyncio.to_thread(load_sources_config)
    if not sources_config:
        return []

    tasks = [get_source_status_data(source) for source in sources_config]
    statuses = await asyncio.gather(*tasks, return_exceptions=True)

    results = []
    for source, status in zip(sources_config, statuses, strict=True):
        if isinstance(status, BaseException):
            results.append(
                {
                    "name": source.get("name"),
                    "type": source.get("type"),
                    "enabled": source.get("enabled", True),
                    "last_sync": None,
                    "rows": None,
                    "status": "unknown",
                }
            )
            continue
        results.append(
            {
                "name": status.name,
                "type": status.type,
                "enabled": status.enabled,
                "last_sync": status.last_sync,
                "rows": status.row_count,
                "status": status.status,
                "possible_duplicates": status.possible_duplicates,
                "possible_duplicates_message": status.possible_duplicates_message,
            }
        )
    return results


@mcp.tool()
def get_catalog(source_filter: str | None = None) -> dict[str, Any]:
    """Get the data catalog: all tables grouped by schema with row counts.

    Args:
        source_filter: Optional source name to filter tables (e.g. "my_stripe_source")

    Returns dict with tables_by_schema (schema -> list of table names) and total count.
    """
    project_root = _get_project_root()
    db_path = project_root / "data" / "warehouse.duckdb"
    if not db_path.exists():
        return {"error": "No warehouse found. Run dango sync first."}

    try:
        conn = _connect_readonly_with_retry(db_path)
        try:
            tables = conn.execute(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_type = 'BASE TABLE' ORDER BY table_schema, table_name"
            ).fetchall()
        finally:
            conn.close()

        catalog: dict[str, list[str]] = {}
        for schema, tname in tables:
            if source_filter and source_filter not in schema and source_filter not in tname:
                continue
            catalog.setdefault(schema, []).append(tname)

        return {"tables_by_schema": catalog, "total": sum(len(v) for v in catalog.values())}
    except Exception as e:
        return {"error": _safe_error(describe_error(e, project_root))}


@mcp.tool()
def get_lineage(model_name: str | None = None) -> dict[str, Any]:
    """Get dbt lineage from the manifest. Shows source -> staging -> intermediate -> mart flow.

    Args:
        model_name: Optional model to get lineage for. If omitted returns full DAG summary.

    Returns dict with nodes and edges representing the data lineage graph.
    """
    project_root = _get_project_root()
    manifest_path = project_root / "dbt" / "target" / "manifest.json"
    if not manifest_path.exists():
        return {"error": "No dbt manifest found. Run dango run first."}

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        nodes = manifest.get("nodes", {})
        sources = manifest.get("sources", {})

        if model_name:
            # Use the manifest's own dict key as the unique_id rather than
            # reconstructing "model.{package_name}.{model_name}" by hand —
            # that reconstruction breaks for versioned dbt models (dbt-core
            # 1.5+), whose real unique_id has a ".vN" suffix the manual
            # string wouldn't include, silently making referenced_by empty.
            target_entry = next(
                ((k, n) for k, n in nodes.items() if n.get("name") == model_name), None
            )
            if not target_entry:
                return {"error": f"Model '{model_name}' not found in manifest"}
            target_unique_id, target = target_entry
            return {
                "name": model_name,
                "path": target.get("original_file_path"),
                "depends_on": target.get("depends_on", {}).get("nodes", []),
                "referenced_by": [
                    k
                    for k, n in nodes.items()
                    if target_unique_id in n.get("depends_on", {}).get("nodes", [])
                ],
            }

        # Full summary
        return {
            "model_count": len([n for n in nodes.values() if n.get("resource_type") == "model"]),
            "source_count": len(sources),
            "models": [
                {
                    "name": n["name"],
                    "schema": n.get("schema"),
                    "layer": _infer_layer(n["name"], n.get("original_file_path")),
                }
                for n in nodes.values()
                if n.get("resource_type") == "model"
            ],
        }
    except Exception as e:
        return {"error": _safe_error(e)}


@mcp.tool()
def list_models() -> list[dict[str, Any]]:
    """List all dbt models with their layer, schema, and file path.

    Returns list of dicts with: name, layer, schema, path.
    """
    project_root = _get_project_root()
    manifest_path = project_root / "dbt" / "target" / "manifest.json"
    if not manifest_path.exists():
        return [{"error": "No manifest found. Run dango run first."}]

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        return [
            {
                "name": n["name"],
                "layer": _infer_layer(n["name"], n.get("original_file_path")),
                "schema": n.get("schema"),
                "path": n.get("original_file_path"),
            }
            for n in manifest.get("nodes", {}).values()
            if n.get("resource_type") == "model"
        ]
    except Exception as e:
        return [{"error": _safe_error(e)}]


@mcp.tool()
def get_model_sql(model_name: str) -> dict[str, Any]:
    """Get the SQL source for a dbt model.

    Args:
        model_name: Model name (e.g. "stg_stripe__customers")

    Returns dict with: name, sql, path.
    """
    project_root = _get_project_root()
    manifest_path = project_root / "dbt" / "target" / "manifest.json"
    if not manifest_path.exists():
        return {"error": "No manifest found. Run dango run first."}

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        node = next(
            (n for n in manifest.get("nodes", {}).values() if n.get("name") == model_name),
            None,
        )
        if not node:
            return {"error": f"Model '{model_name}' not found"}

        sql_path = project_root / "dbt" / node.get("original_file_path", "")
        sql = (
            sql_path.read_text(encoding="utf-8") if sql_path.exists() else node.get("raw_code", "")
        )
        return {"name": model_name, "sql": sql, "path": str(sql_path)}
    except Exception as e:
        return {"error": _safe_error(e)}


@mcp.tool()
async def query(sql: str, row_limit: int = 500) -> dict[str, Any]:
    """Run a read-only SQL query against the DuckDB warehouse.

    Args:
        sql: SQL query to execute. Must be a single SELECT statement (WITH ... SELECT
            CTEs are allowed). Multi-statement SQL is rejected. Capped at
            102,400 characters (matches the web query endpoint).
        row_limit: Maximum rows to return (default 500, max 500).

    Returns dict with: columns, rows, row_count, truncated. Times out after the
    project's configured api.query_timeout_seconds (default 30s, matching the
    web query endpoint) — the tool call returns an error at that point *and*
    the in-flight DuckDB query is interrupted, not just abandoned in the
    background.

    PII-flagged columns are masked by default by output name only (aliases, expressions,
    filters, aggregates are not covered; see pii_masking); opt out: api.mcp_mask_pii: false.
    """
    if len(sql) > _MAX_QUERY_SQL_LENGTH:
        return {"error": f"SQL query too long (max {_MAX_QUERY_SQL_LENGTH} characters)"}

    try:
        _validate_select_only(sql)
    except ValueError as e:
        return {"error": _safe_error(e)}

    row_limit = min(row_limit, 500) if row_limit > 0 else 500

    project_root = _get_project_root()
    db_path = project_root / "data" / "warehouse.duckdb"
    if not db_path.exists():
        return {"error": "No warehouse found. Run dango sync first."}

    timeout_seconds = _get_query_timeout_seconds(project_root)

    from dango.cli.commands.mcp_governance import _mcp_pii_mask_columns
    from dango.governance.pii_masking import mask_query_result

    mask = await asyncio.to_thread(_mcp_pii_mask_columns, project_root)

    try:
        conn = await asyncio.to_thread(_connect_readonly_with_retry, db_path)
    except Exception as e:
        return {"error": _safe_error(describe_error(e, project_root))}

    # asyncio.to_thread cannot forcibly stop a worker thread once it has
    # started executing — a plain asyncio.wait_for() around it only stops
    # *waiting*; the query keeps running in the background against the
    # shared default thread-pool executor. asyncio.shield() keeps a live
    # handle to that task so that on timeout we can call conn.interrupt()
    # (DuckDB's own thread-safe query cancellation) and then briefly wait
    # for the worker to actually unwind before closing the connection out
    # from under it — closing concurrently with an in-flight query is not a
    # documented-safe operation, interrupt-then-close is.
    task = asyncio.create_task(
        asyncio.to_thread(_execute_query_on_connection, conn, sql, row_limit)
    )
    try:
        result = await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
        return mask_query_result(result, mask) if mask is not None else result
    except asyncio.TimeoutError:
        conn.interrupt()
        try:
            await asyncio.wait_for(task, timeout=5)
        except Exception:
            pass  # already reporting the timeout below regardless of how the interrupted query unwound
        return {"error": f"Query timed out after {timeout_seconds} seconds"}
    except Exception as e:
        return {"error": _safe_error(e)}
    finally:
        if task.done():
            await asyncio.to_thread(conn.close)
        # else: worker thread never unwound within the grace period above —
        # extremely rare (interrupt() failing to take effect). Leaking the
        # connection handle until it eventually finishes and is garbage
        # collected is safer than closing underneath a still-running thread.


@mcp.tool()
def get_sync_history(source_name: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
    """Get recent sync history for a source or all sources.

    Args:
        source_name: Optional source name filter. If omitted, returns the most
            recent entries across all configured sources.
        limit: Number of recent records to return (default 10).

    Returns list of dicts with: source, status, rows_processed (rows in the tables this
    sync loaded, counted after it; a table the sync wrote nothing to is not counted, so
    this can be lower than what the source holds), duration_seconds, timestamp,
    full_refresh.
    """
    project_root = _get_project_root()
    from dango.utils.sync_history import load_sync_history

    try:
        if source_name:
            history = load_sync_history(project_root, source_name, limit)
            return [{**h, "source": source_name} for h in history]

        from dango.config.helpers import load_config

        config = load_config(project_root)
        combined: list[dict[str, Any]] = []
        for source in config.sources.sources:
            for h in load_sync_history(project_root, source.name, limit):
                combined.append({**h, "source": source.name})
        combined.sort(key=lambda h: h.get("timestamp") or "", reverse=True)
        return combined[:limit]
    except Exception as e:
        return [{"error": _safe_error(e)}]


# ── Setup + status commands ───────────────────────────────────────────────────


@click.group("mcp")
def mcp_group() -> None:
    """MCP server for AI coding agents (Claude Code, Cursor, Windsurf)."""


@mcp_group.command("run")
@click.pass_context
def mcp_run(ctx: click.Context) -> None:
    """Start the MCP stdio server. Called automatically by LLM clients — do not run manually."""
    import sys

    from dango.cli.commands.mcp_helpers import _check_version_compatibility

    # One-time startup diagnostic (1.0.8-OPS-4), not a hard gate: a bad
    # DANGO_PROJECT_ROOT or version mismatch is surfaced to stderr (stdout is
    # reserved for the JSON-RPC protocol -- see module docstring), but the
    # server still starts. Every individual tool call already raises its own
    # RuntimeError via _get_project_root() if the project can't be resolved,
    # so failing to resolve it here must not crash startup itself -- that
    # would just trade one error surface for a less informative one.
    try:
        project_root = _get_project_root()
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
    else:
        try:
            warning = _check_version_compatibility(project_root)
        except Exception as e:  # noqa: BLE001 -- startup diagnostic must never crash the server
            warning = f"Warning: could not check version compatibility: {e}"
        if warning:
            print(warning, file=sys.stderr)

    # show_banner=False: fastmcp's default banner is harmless to the stdio
    # protocol (it renders to stderr), but showing it also triggers a
    # blocking network call to PyPI to check for a newer fastmcp version on
    # every server start. Dango's MCP server is spawned fresh by the LLM
    # client on every session — that's an unwanted, un-opt-in-able outbound
    # call on the local-stdio-only surface this session's egress gate exists
    # to protect. Suppress it.
    mcp.run(show_banner=False)


# ── Register subcommands / tools from separate modules ──────────────────────────
# Each module self-registers on import: Click subcommands via @mcp_group.command()
# (mcp_setup) or tools via @mcp.tool(). Split out to keep this file under the
# 500-line file-size check; add new tool modules to the tuple below.
import importlib  # noqa: E402

_REGISTRATION_MODULES = (
    "mcp_debug",
    "mcp_docs",
    "mcp_governance",
    "mcp_models",
    "mcp_operations",
    "mcp_remote",
    "mcp_schedules",
    "mcp_sources",
    "mcp_setup",
)
for _module in _REGISTRATION_MODULES:
    importlib.import_module(f"dango.cli.commands.{_module}")
