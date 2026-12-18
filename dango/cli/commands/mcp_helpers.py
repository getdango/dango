"""dango/cli/commands/mcp_helpers.py

Shared helpers for the MCP server's read tools (dango/cli/commands/mcp_server.py)
and, since 1.0.8-OPS-3, _git_warnings() below for the mutation tools in
mcp_sources.py and mcp_schedules.py. Split out purely to keep mcp_server.py under the file-size
check — these are plain functions, not Click-registered commands, so there's
no cross-file command-registration pattern involved (unlike mcp_setup.py),
just a normal helper extraction.

Safe to import at mcp_server.py's module top level despite the "lazy Dango
imports only" rule for that file: this module itself does zero dango.*
imports at its own top level (stdlib only below) — find_project_root,
duckdb, and sqlglot are all imported lazily inside the function bodies here,
same discipline as before the split. Importing *this* module is inert.

Patchability note: mcp_server.py does `from mcp_helpers import _get_project_root,
_validate_select_only, ...`, which re-binds those names into mcp_server's own
module namespace. Patching `mcp_server._get_project_root` etc. in a test
works correctly for any *mcp_server.py* function that calls it, because a
bare-name lookup at call time resolves against the caller's own module
globals. It would NOT work for a call made from *within this file* (a
function defined here calling another function defined here resolves
against mcp_helpers's globals, not mcp_server's re-exported copy) — which is
exactly why _execute_query_on_connection below takes an already-open
connection instead of calling _connect_readonly_with_retry itself.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


@contextmanager
def fastmcp_without_dotenv() -> Iterator[None]:
    """Import ``fastmcp`` inside this block so it does not read ``./.env``.

    ``fastmcp`` builds its settings object when it is imported, and ``pydantic-settings`` then
    reads ``.env`` from the *current working directory*: a stray file there (for example one
    saved in cp1252 on Windows) made every ``dango`` command fail with a ``UnicodeDecodeError``
    before any Dango code ran. ``fastmcp`` documents ``FASTMCP_ENV_FILE`` as the name of that
    file and reads it once, at import time; an empty value names no file. Only the implicit
    default (``./.env``) is neutralised: when the user set ``FASTMCP_ENV_FILE`` themselves
    (including to a file that is not UTF-8) it is left exactly as it is, so their choice is
    honoured. The variable is put back afterwards so child processes see the caller's
    environment unchanged. ``FASTMCP_*`` settings from the real environment always apply.
    Dango's own project ``.env`` handling is separate and unaffected.
    """
    name = "FASTMCP_ENV_FILE"
    if name in os.environ:
        yield
        return
    os.environ[name] = ""
    try:
        yield
    finally:
        os.environ.pop(name, None)


def _get_project_root() -> Path:
    """Get project root for MCP tools.

    Prefers the explicit ``DANGO_PROJECT_ROOT`` env var (set by ``dango mcp
    setup``'s config entry -- see mcp_setup.py) over cwd-based resolution,
    which is a known anti-pattern for long-lived MCP server processes: the
    cwd at client-spawn time may not match the intended project, and every
    other `dango` CLI command's cwd-walking behavior assumes a short-lived
    process invoked fresh each time, not a server that stays alive for an
    entire LLM client session (1.0.8-OPS-4; see BUGS-FOUND.md's two MCP
    entries, 2026-09-07, for the full investigation). Falls back to
    find_project_root()'s cwd-walking only when the env var is unset, so a
    manually-invoked `dango mcp run` (or any config predating this change)
    keeps working exactly as before.

    Raises RuntimeError if neither resolves to a real project.
    """
    import os

    env_root = os.environ.get("DANGO_PROJECT_ROOT")
    if env_root:
        path = Path(env_root)
        if (path / ".dango" / "project.yml").exists():
            return path
        raise RuntimeError(
            f"DANGO_PROJECT_ROOT is set to {env_root!r} but no .dango/project.yml "
            "found there. Re-run `dango mcp setup` from inside the correct project."
        )

    from dango.config.helpers import find_project_root

    try:
        return find_project_root()
    except Exception:
        raise RuntimeError(
            "Not inside a Dango project. cd into your project directory first."
        ) from None


def _safe_error(error: BaseException | str) -> str:
    """Error text for a tool result with the project's secret values and secret patterns masked.

    An exception's text can quote a connection string or a value from ``.env`` /
    ``.dlt/secrets.toml``; the agent's client may log or show it. Patterns only when no project
    resolves. Never raises.
    """
    text = error if isinstance(error, str) else str(error)
    try:
        from dango.utils.redact import redact_project_text

        try:
            root: Path | None = _get_project_root()
        except Exception:  # noqa: BLE001 - no project: mask the patterns only
            root = None
        return redact_project_text(root, text)
    except Exception:  # noqa: BLE001 - never return unmasked text
        return "error text withheld (it could not be checked for secrets)"


def _check_version_compatibility(project_root: Path) -> str | None:
    """Compare this running dango's version against the project's own
    recorded version (set once, at `dango init` time -- see
    config/models.py's `ProjectContext.dango_version`). Returns a warning
    string if they differ, None if they match or the project has no recorded
    version to compare against (e.g. very old projects created before this
    field existed).

    Called once at MCP server startup (mcp_server.py's `mcp_run()`), not from
    `_get_project_root()` -- this is a one-time startup diagnostic, not
    something every tool call should re-verify. Guards against the scenario
    BUGS-FOUND.md documented live: a machine with two real dango installs at
    different code versions, where the MCP config's pinned binary path and
    DANGO_PROJECT_ROOT's resolved project have no compatibility check
    between them today.
    """
    from dango import __version__ as running_version
    from dango.config.helpers import get_config

    config = get_config(project_root)
    recorded_version = config.project.dango_version
    if recorded_version and recorded_version != running_version:
        return (
            f"Warning: this MCP server is running dango {running_version}, but "
            f"this project was last touched by dango {recorded_version}. Results "
            "may be incorrect if the versions have incompatible changes. Run "
            "`dango mcp setup` again from this project's own environment if this "
            "looks wrong."
        )
    return None


def _git_warnings(project_root: Path) -> list[str]:
    """Non-blocking git-state warnings (on main/master, dirty tree, detached
    HEAD) for a repo-mutating MCP tool. No human to prompt over stdio, so
    callers fold this into their return dict as a `git_warning` key instead
    of printing (1.0.8-OPS-3). [] for a non-git project or a clean branch."""
    from dango.utils.git_info import check_mutation_guardrails, collect_git_info

    git_info = collect_git_info(project_root)
    if not git_info.is_git_repo:
        return []
    return list(check_mutation_guardrails(git_info).warnings)


def _infer_layer(model_name: str, file_path: str | None = None) -> str:
    """Layer from the model's directory (models/staging|intermediate|marts/...), then name prefix."""
    if file_path:
        parts = file_path.replace("\\", "/").split("/")[:-1]
        if "models" in parts:
            top = parts[parts.index("models") + 1 :][:1]
            if top and top[0] in ("staging", "intermediate", "marts"):
                return top[0]
    if model_name.startswith("stg_"):
        return "staging"
    if model_name.startswith("int_"):
        return "intermediate"
    if model_name.startswith("fct_") or model_name.startswith("dim_"):
        return "marts"
    return "other"


def _validate_select_only(sql: str) -> None:
    """Validate that *sql* is a single SELECT (or WITH ... SELECT) statement.

    Uses sqlglot for AST-level validation (mirrors dango/web/routes/query.py's
    `_validate_sql`) and fails closed if sqlglot cannot be imported. Raises
    ValueError on rejection.
    """
    if not sql.strip():
        raise ValueError("SQL query is empty")

    try:
        import sqlglot
        import sqlglot.expressions as exp
    except ImportError:
        raise ValueError("SQL validation is unavailable (sqlglot is not installed)") from None

    try:
        statements = [s for s in sqlglot.parse(sql, dialect="duckdb") if s is not None]
    except Exception as e:
        raise ValueError(f"Invalid SQL syntax: {e}") from None

    if len(statements) == 0:
        raise ValueError("Empty SQL statement")
    if len(statements) > 1:
        raise ValueError("Multiple SQL statements are not allowed")
    if not isinstance(statements[0], exp.Select):
        raise ValueError(f"Only SELECT queries are allowed, got {type(statements[0]).__name__}")


def _connect_readonly_with_retry(db_path: Path) -> Any:
    """Open a locked, read-only DuckDB connection, retrying briefly on IOException.

    The connection comes from dango.utils.query_connection: external access
    (files, URLs, extensions, ATTACH) is off and configuration is locked; the
    memory limit is api.query_memory_limit of the project that owns *db_path*
    (<project>/data/warehouse.duckdb, as every caller builds it).

    DuckDB is single-writer (see VAL-003 finding); a concurrent sync can
    transiently hold the write lock even though read-only connections are
    normally allowed alongside a writer. Mirrors the retry in
    dango/web/routes/query.py's `_execute_query`.
    """
    import time

    import duckdb

    from dango.utils.query_connection import open_locked_query_connection

    memory_limit = _get_query_memory_limit(Path(db_path).parent.parent)
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            return open_locked_query_connection(db_path, memory_limit=memory_limit)
        except duckdb.IOException as e:
            last_exc = e
            if attempt < 2:
                time.sleep(0.1 * (2**attempt))
    assert last_exc is not None
    raise last_exc


def _get_query_timeout_seconds(project_root: Path) -> float:
    """Read api.query_timeout_seconds from project.yml, mirroring
    web/routes/query.py's `_get_api_config` so the MCP `query()` tool honors
    the same per-project configured timeout, not just the same hardcoded
    default. Falls back to 30s (ApiConfig's own default) if unset/unreadable.
    """
    try:
        from dango.config.helpers import load_config

        config = load_config(project_root)
        return config.api.query_timeout_seconds
    except Exception:
        return 30


def _get_query_memory_limit(project_root: Path) -> str:
    """Read api.query_memory_limit from project.yml (sibling of
    `_get_query_timeout_seconds`). Never fails the query over config trouble:
    an unreadable project.yml or an invalid value falls back to "1GB" and logs
    a warning via stdlib logging (never stdout, which is MCP's JSON-RPC channel).
    """
    try:
        from dango.config.helpers import load_config

        return load_config(project_root).api.query_memory_limit
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "query_memory_limit_config_unreadable (%s); using the 1GB default",
            type(exc).__name__,
        )
        return "1GB"


def _execute_query_on_connection(conn: Any, sql: str, row_limit: int) -> dict[str, Any]:
    """Blocking DuckDB query execution against an *already-open* connection.

    Run via asyncio.to_thread from query(). Deliberately does not create or
    close the connection itself, and does not call _connect_readonly_with_retry
    — the caller (query()) owns the connection's full lifecycle (create,
    conn.interrupt() on timeout, close) so it can cancel an in-flight query
    from the awaiting coroutine while this function is still running in a
    worker thread. Keeping connection creation out of this function also
    means it's callable from mcp_server.py's own namespace-resolved
    _connect_readonly_with_retry when needed, rather than only the copy in
    this module's globals — see the module docstring's patchability note.
    """
    rel = conn.execute(sql)
    columns = [d[0] for d in rel.description]
    raw_rows = rel.fetchmany(row_limit + 1)
    truncated = len(raw_rows) > row_limit
    rows = [list(r) for r in raw_rows[:row_limit]]
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
    }
