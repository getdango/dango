"""dango/cli/commands/mcp_debug.py

Read-only MCP debugging tools: project validation, logs, platform status, and warehouse health.
"""

from __future__ import annotations

import errno
import json
import re
import sys
from pathlib import Path
from typing import Any

from dango.cli.commands.mcp_helpers import _get_project_root, _safe_error
from dango.cli.commands.mcp_server import mcp
from dango.utils.duckdb_lock_text import describe_error, is_duckdb_lock_error
from dango.utils.redact import SECRET_KEY_RE, load_secret_values, redact_text

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_TAIL_BYTES = 2 * 1024 * 1024
_MAX_LINES = 500
_MAX_STR = 2000
_MAX_TOTAL = 200_000  # serialized-size budget for one get_logs result
_LOG_FILES = {
    "activity": Path(".dango") / "logs" / "activity.jsonl",
    "dango": Path(".dango") / "logs" / "dango.log",
    "dbt": Path("dbt") / "logs" / "dbt.log",
}


def _redact_text(text: str, secrets: frozenset[str] = frozenset()) -> str:
    """Mask secret-looking key=value pairs and URL credentials, plus known secret values."""
    return redact_text(text, secrets)


def _redact_obj(obj: Any, secrets: frozenset[str] = frozenset()) -> Any:
    """Recursively mask values whose KEY looks secret."""
    if isinstance(obj, dict):
        return {
            k: (
                "****"
                if isinstance(k, str) and SECRET_KEY_RE.search(k)
                else _redact_obj(v, secrets)
            )
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_obj(v, secrets) for v in obj]
    if isinstance(obj, str):
        return _redact_text(obj, secrets)
    return obj


def _truncate_obj(obj: Any) -> tuple[Any, bool]:
    """Truncate every string to _MAX_STR chars; return (obj, changed)."""
    if isinstance(obj, dict):
        out = {}
        changed = False
        for k, v in obj.items():
            out[k], c = _truncate_obj(v)
            changed = changed or c
        return out, changed
    if isinstance(obj, list):
        items = [_truncate_obj(v) for v in obj]
        return [i[0] for i in items], any(i[1] for i in items)
    if isinstance(obj, str) and len(obj) > _MAX_STR:
        return obj[:_MAX_STR] + "...", True
    return obj, False


def _read_tail_lines(path: Path) -> list[str]:
    """Last _TAIL_BYTES of a file as lines; drops a leading partial line."""
    size = path.stat().st_size
    with open(path, "rb") as f:
        seeked = size > _TAIL_BYTES
        if seeked:
            f.seek(size - _TAIL_BYTES)
        data = f.read()
    raw_lines = data.split(b"\n")
    if seeked and raw_lines:
        raw_lines = raw_lines[1:]
    lines = [ln.decode("utf-8", errors="replace").rstrip("\r") for ln in raw_lines]
    return lines


# What msvcrt.locking raises for a byte another handle holds: EACCES, or EDEADLOCK (EDEADLK where
# the platform has no EDEADLOCK name).
_WINDOWS_LOCK_HELD_ERRNOS = frozenset({errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)})


def _probe_windows_lock(lock_path: Path) -> bool | None:
    """Whether another handle holds the dbt lock on Windows; None when the probe cannot tell.

    Takes the same one-byte msvcrt lock as DbtLock, without blocking, and gives it back at once.
    Never creates, truncates or unlinks the file.
    """
    if sys.platform != "win32":
        return None
    if not lock_path.exists():
        return False
    import msvcrt

    try:
        with open(lock_path, "rb") as f:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                return True if exc.errno in _WINDOWS_LOCK_HELD_ERRNOS else None
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass  # closing the handle below releases the byte as well
            return False
    except OSError:
        return None


def _lock_status(project_root: Path) -> dict[str, Any]:
    """Probe the dbt lock without ever creating, truncating or unlinking it."""
    state_dir = project_root / ".dango" / "state"
    lock_path = state_dir / "dbt.lock"
    info_path = state_dir / "dbt.lock.json"
    info: dict[str, Any] | None = None
    try:
        info = json.loads(info_path.read_text(encoding="utf-8")) if info_path.exists() else None
    except (OSError, ValueError):
        info = None
    if sys.platform == "win32":
        win_held = _probe_windows_lock(lock_path)
        if win_held is None:
            return {"held": None, "holder": None, "last_holder": info}
        return {
            "held": win_held,
            "holder": info if win_held else None,
            "last_holder": None if win_held else info,
        }
    held = False
    if lock_path.exists():
        import fcntl

        try:
            with open(lock_path, encoding="utf-8") as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held = True
                else:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            held = False
    return {"held": held, "holder": info if held else None, "last_holder": None if held else info}


@mcp.tool()
def validate_project(
    check_connectivity: bool = False, include_passed: bool = False
) -> dict[str, Any]:
    """Run Dango's project validation (same checks as `dango validate`).

    Does not modify project config or the warehouse; it runs `dbt parse`, which refreshes
    dbt/target artifacts.

    Returns is_valid, pass/warn/fail counts, and the warn/fail checks (all checks when
    include_passed=True). check_connectivity=True makes live API calls to OAuth sources
    and can be slow.
    """
    try:
        from dango.cli.validate import ProjectValidator

        project_root = _get_project_root()
        summary = ProjectValidator(project_root).validate_all(
            display=False, include_connectivity=check_connectivity
        )
        checks = []
        for r in summary["results"]:
            if r.status == "pass" and not include_passed:
                continue
            category, check = r.name.split(": ", 1) if ": " in r.name else ("General", r.name)
            checks.append(
                {"category": category, "check": check, "status": r.status, "message": r.message}
            )
        return {
            "is_valid": summary["is_valid"],
            "counts": {"pass": summary["pass"], "warn": summary["warn"], "fail": summary["fail"]},
            "checks": _redact_obj(checks),
        }
    except Exception as e:  # noqa: BLE001
        return {"error": f"Validation failed: {_safe_error(e)}"}


@mcp.tool()
def get_logs(
    log: str = "activity",
    lines: int = 100,
    level: str | None = None,
    source: str | None = None,
    contains: str | None = None,
) -> dict[str, Any]:
    """Read the tail of a Dango log (secrets redacted, read-only).

    log: "activity" (.dango/logs/activity.jsonl), "dango" (.dango/logs/dango.log) or
    "dbt" (dbt/logs/dbt.log). lines is clamped to 1..500. Filters: level (equality),
    source (activity/dango only), contains (case-insensitive substring). Returns the
    last matching entries, oldest first.
    """
    try:
        if log not in _LOG_FILES:
            return {"error": f"Unknown log '{log}'. Valid values: {', '.join(_LOG_FILES)}"}
        project_root = _get_project_root()
        rel = _LOG_FILES[log]
        path = project_root / rel
        if not path.is_file():
            return {
                "log": log,
                "path": str(rel),
                "entries": [],
                "note": "Log file not found (nothing logged yet)",
            }
        lines = max(1, min(int(lines), _MAX_LINES))
        secrets = load_secret_values(project_root)
        needle = contains.lower() if contains else None
        want_level = level.lower() if level else None
        entries: list[Any] = []
        for raw in _read_tail_lines(path):
            if not raw.strip():
                continue
            if log == "dbt":
                text = _redact_text(_ANSI_RE.sub("", raw), secrets)
                if needle and needle not in text.lower():
                    continue
                if want_level and not re.search(
                    rf"\[\s*{re.escape(want_level)}\s*\]", text, re.IGNORECASE
                ):
                    continue
                entries.append({"line": text})
                continue
            try:
                parsed: Any = json.loads(raw)
            except ValueError:
                parsed = None
            if not isinstance(parsed, dict):
                if want_level or source:
                    continue
                parsed = {"raw": _redact_text(raw, secrets)}
                if needle and needle not in parsed["raw"].lower():
                    continue
                entries.append(parsed)
                continue
            if want_level and str(parsed.get("level", "")).lower() != want_level:
                continue
            if source:
                val = parsed.get("source", parsed.get("sources"))
                if not (val == source or (isinstance(val, list) and source in val)):
                    continue
            parsed = _redact_obj(parsed, secrets)
            if needle and needle not in json.dumps(parsed, default=str).lower():
                continue
            entries.append(parsed)
        entries = entries[-lines:]
        entries, truncated = _truncate_obj(entries)
        while len(entries) > 1 and len(json.dumps(entries, default=str)) > _MAX_TOTAL:
            entries = entries[1:]
            truncated = True
        return {"log": log, "path": str(rel), "entries": entries, "truncated": truncated}
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not read logs: {_safe_error(e)}"}


@mcp.tool()
def get_platform_status() -> dict[str, Any]:
    """Show whether this project's Dango server is running, the dbt/sync write-lock
    holder, and warehouse file info (read-only)."""
    try:
        import dango
        from dango.cli.helpers.process_manager import is_project_server_running
        from dango.config.helpers import load_config

        project_root = _get_project_root()
        config = load_config(project_root)
        running = is_project_server_running(project_root)
        port = config.platform.port
        wh = project_root / "data" / "warehouse.duckdb"
        exists = wh.exists()
        scheduler: dict[str, Any] | None = None
        if running:
            from dango.cli.commands.schedule import _query_scheduler_api

            api = _query_scheduler_api(project_root)
            if api:
                scheduler = {
                    "running": bool(api.get("running")),
                    "job_count": int(api.get("job_count", 0)),
                    "schedules_loaded": sum(1 for e in api.get("schedules", []) if e.get("loaded")),
                }
        return {
            "project": config.project.name,
            "dango_version": dango.__version__,
            "server_running": running,
            "port": port,
            "web_url": f"http://localhost:{port}" if running else None,
            "scheduler": scheduler,
            "dbt_lock": _lock_status(project_root),
            "warehouse": {
                "path": "data/warehouse.duckdb",
                "exists": exists,
                "size_mb": round(wh.stat().st_size / 1_048_576, 1) if exists else None,
            },
        }
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not get platform status: {_safe_error(e)}"}


_BUSY = "Warehouse is busy (a sync or dbt build is writing); retry shortly"


def _warehouse_error(e: Exception) -> dict[str, Any]:
    if is_duckdb_lock_error(e):
        return {"error": _safe_error(describe_error(e))}
    text = _safe_error(e)
    if "lock" in text.lower() or "already open" in text.lower():
        return {"error": _BUSY}
    return {"error": text}


@mcp.tool()
def get_warehouse_health() -> dict[str, Any]:
    """Find orphaned raw tables (no matching configured source) and report DuckDB health
    (read-only)."""
    try:
        from dango.config.helpers import load_config
        from dango.utils.db_health import check_duckdb_health, find_orphaned_tables

        project_root = _get_project_root()
        db_path = project_root / "data" / "warehouse.duckdb"
        if not db_path.exists():
            return {"error": "No warehouse found. Run a sync first."}
        try:
            orphans = find_orphaned_tables(db_path, load_config(project_root))
            health = check_duckdb_health(db_path)
        except Exception as e:  # noqa: BLE001
            return _warehouse_error(e)
        return {
            "orphaned_tables": [{"schema": s, "table": t, "rows": r} for s, t, r in orphans],
            "health": json.loads(json.dumps(health, default=str)),
        }
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not check warehouse health: {_safe_error(e)}"}
