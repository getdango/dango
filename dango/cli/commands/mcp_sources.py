"""dango/cli/commands/mcp_sources.py

MCP source tools: discover types, configure, update, enable/disable, validate and remove data sources.
"""

from __future__ import annotations

import dataclasses
import fnmatch
import glob
import posixpath
import shutil
from pathlib import Path
from typing import Any

from dango.cli.commands.mcp_helpers import _get_project_root, _git_warnings
from dango.cli.commands.mcp_server import mcp

_FILE_SUFFIXES = {".csv", ".json", ".jsonl", ".ndjson", ".parquet"}

# Hidden legacy source types -> the type new sources should use. Existing sources of these
# types keep working through update/validate/enable/remove; only new setup is steered.
_LEGACY_SOURCE_TYPES: dict[str, str] = {"csv": "local_files"}


def _legacy_note(source_type: str) -> str:
    return (
        f"'{source_type}' is a legacy type; use source_type 'local_files' "
        "(CSV, JSON, JSONL, Parquet) and pass file_path to import a local file."
    )


def _service_error(e: Any) -> dict[str, Any]:
    """Service errors verbatim: agents fix settings from these exact messages."""
    return {"error": "; ".join(e.errors), "errors": list(e.errors)}


def _creds(reqs: Any) -> list[dict[str, Any]]:
    return [dataclasses.asdict(r) for r in reqs]


def _next_steps(source_name: str, reqs: Any) -> list[str]:
    steps: list[str] = []
    for r in reqs:
        if r.kind == "env_var":
            steps.append(f"Ask the user to set {r.name} in .env")
        elif r.kind == "oauth":
            steps.append(f"Ask the user to run: {r.command}")
        else:
            steps.append(f"Ask the user to fill credentials in .dlt/secrets.toml ({r.detail})")
    steps.append(
        f"Then call validate_source('{source_name}') and run_sync(source_name='{source_name}')"
    )
    return steps


def _with_git_warning(result: dict[str, Any], project_root: Path) -> dict[str, Any]:
    try:
        warnings = _git_warnings(project_root)
    except Exception:  # noqa: BLE001 - the change already landed; never report it as failed
        warnings = []
    if warnings:
        result["git_warning"] = warnings
    return result


def _result_dict(r: Any, status: str, extra_files: list[str] | None = None) -> dict[str, Any]:
    from dango.ingestion.sources.setup_lifecycle import redact_env_fields

    return {
        "status": status,
        "source_name": r.source_name,
        "source_type": r.source_type,
        "source_config": redact_env_fields(r.source_config),
        "files_changed": list(r.files_changed) + (extra_files or []),
        "credentials_required": _creds(r.credentials_required),
        "warnings": list(r.warnings),
        "validation_errors": list(r.validation_errors),
        "next_steps": _next_steps(r.source_name, r.credentials_required),
    }


_DATE_NOTE = (
    "Dates such as 03/04/2026 are ambiguous (day and month both 12 or below, two-digit years, "
    "or files that disagree): DuckDB guesses per file and the sync warns. When the files have "
    "them, ask the user how they are written and set date_format (and timestamp_format for "
    "date-and-time columns) in config, e.g. '%d/%m/%Y' or '%m/%d/%Y'. Values that do not match "
    "then fail that file with a reason; ISO dates (2026-06-05) need no setting."
)


@mcp.tool()
def list_source_types() -> list[dict[str, Any]]:
    """List all available source types in the Dango registry.

    Returns list of dicts with: type, name, description, auth_type, category, setup_supported
    (False means the type can only be configured with the `dango source add` CLI wizard).
    """
    from dango.ingestion.sources.registry import SOURCE_REGISTRY
    from dango.ingestion.sources.setup_service import get_setup_schema

    out = []
    for k, v in SOURCE_REGISTRY.items():
        if not v.get("wizard_enabled", True):
            continue
        try:
            supported = bool(get_setup_schema(k)["setup_supported"])
        except Exception:  # noqa: BLE001
            supported = False
        out.append(
            {
                "type": k,
                "name": v.get("display_name", k),
                "description": v.get("description", ""),
                "auth_type": v.get("auth_type", "none"),
                "category": v.get("category", "other"),
                "setup_supported": supported,
            }
        )
    return out


@mcp.tool()
def get_source_setup_schema(source_type: str) -> dict[str, Any]:
    """Describe the settings a source type needs (fields, defaults, credential handling).

    Supply only fields with `managed_by == "agent"` to create_source/update_source. Fields marked
    `user_secret` or `oauth` are handled by the user (env vars, `dango oauth <type>`); never ask
    for or pass secret values. `rest_api`, `dlt_native`, `inbox` and types with
    `setup_supported: false` are CLI-only.
    """
    try:
        from dango.ingestion.sources.setup_service import SourceSetupError, get_setup_schema

        try:
            schema = dict(get_setup_schema(source_type))
            if source_type in _LEGACY_SOURCE_TYPES:
                schema["use_instead"] = _LEGACY_SOURCE_TYPES[source_type]
                schema["note"] = _legacy_note(source_type)
            elif source_type in ("local_files", "csv"):
                note = _DATE_NOTE
                if source_type == "local_files":
                    note = (
                        "To import a local file, pass file_path to create_source and omit "
                        "'directory': the file is copied to data/uploads/<source_name>/. "
                    ) + note
                schema["note"] = note
            return schema
        except SourceSetupError as e:
            return _service_error(e)
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not read setup schema: {type(e).__name__}"}


def _validate_file(src: Path, prepared: Any, project_root: Path) -> tuple[Path | None, str | None]:
    """Return (destination, error) for a local file to be copied into the source directory."""
    if not src.is_file():
        return None, f"file_path '{src}' does not exist or is not a regular file"
    if src.suffix.lower() not in _FILE_SUFFIXES:
        return None, f"Unsupported file type '{src.suffix}'; use one of {sorted(_FILE_SUFFIXES)}"
    pattern = str(prepared.params.get("file_pattern") or "*")
    if not fnmatch.fnmatch(src.name, pattern):
        return None, f"File name '{src.name}' does not match file_pattern '{pattern}'"
    dest = project_root / str(prepared.params["directory"]) / src.name
    if dest.is_symlink():
        return None, f"{dest.relative_to(project_root)} is a symlink; refusing to write through it"
    if dest.exists() and dest.resolve() != src.resolve():
        if dest.read_bytes() != src.read_bytes():
            return None, f"A different file already exists at {dest.relative_to(project_root)}"
    return dest, None


@mcp.tool()
def create_source(
    source_type: str,
    source_name: str,
    config: dict[str, Any] | None = None,
    description: str | None = None,
    empty_sync_policy: str | None = None,
    file_path: str | None = None,
) -> dict[str, Any]:
    """Configure a new data source with validated settings.

    Call get_source_setup_schema(source_type) first and pass only agent-managed fields in
    `config`. Never pass secret values: credentials come back in `credentials_required` with
    `next_steps` to relay to the user (set an env var in .env, run `dango oauth <type>`).
    For a local CSV/JSON/Parquet file give `file_path` (local_files only): it is copied into the
    project (data/uploads/<source_name>/) so it works on other machines and in the cloud. Only
    pass files the user asked to import: the copy lands inside the project and may be committed.
    Then validate_source and run_sync.

    Returns dict with: status, source_name, source_type, source_config, files_changed,
    credentials_required, warnings, validation_errors, next_steps, git_warning (if any),
    or error/errors.
    """
    project_root = _get_project_root()
    if source_type in _LEGACY_SOURCE_TYPES:
        msg = _legacy_note(source_type)
        return {"error": msg, "errors": [msg]}
    if file_path and source_type != "local_files":
        return {
            "error": "file_path is only supported for local_files sources",
            "errors": ["file_path is only supported for local_files sources"],
        }
    copied: Path | None = None
    made_dir: Path | None = None
    try:
        from dango.ingestion.sources.setup_service import (
            SourceSetupError,
            apply_source,
            prepare_source,
            require_agent_setup_supported,
        )

        try:
            require_agent_setup_supported(source_type)
            params = dict(config or {})
            if file_path:
                upload_dir = f"data/uploads/{source_name}"
                given = params.get("directory")
                if given and posixpath.normpath(str(given).replace("\\", "/")) != upload_dir:
                    msg = (
                        f"With file_path the file is copied to {upload_dir}/; omit 'directory' "
                        f"from config (got '{given}')"
                    )
                    return {"error": msg, "errors": [msg]}
                params["directory"] = upload_dir
            prepared = prepare_source(
                project_root,
                source_type,
                source_name,
                params,
                description=description,
                empty_sync_policy=empty_sync_policy,
                reject_existing_credentials=True,
                # Defence in depth: the URL-type sources are agent-gated today.
                require_https=True,
            )
            extra: list[str] = []
            if file_path:
                src = Path(file_path).expanduser()  # users write ~/data/x.csv
                src = src if src.is_absolute() else project_root / src
                dest, err = _validate_file(src, prepared, project_root)
                if err or dest is None:
                    return {"error": err, "errors": [err]}
                if not dest.exists():
                    if not dest.parent.exists():
                        made_dir = dest.parent
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    copied = dest  # set first so a partial copy is cleaned up too
                    shutil.copy2(src, dest)
                extra.append(str(dest.relative_to(project_root)))
            result = apply_source(project_root, prepared)
        except SourceSetupError as e:
            _undo_copy(copied, made_dir)
            return _service_error(e)
        except Exception:
            _undo_copy(copied, made_dir)
            raise
    except Exception as e:  # noqa: BLE001
        return {"error": f"create_source failed: {type(e).__name__}: {e}"}
    return _with_git_warning(_result_dict(result, "created", extra), project_root)


def _undo_copy(copied: Path | None, made_dir: Path | None) -> None:
    try:
        if copied is not None:
            copied.unlink(missing_ok=True)
        if made_dir is not None and made_dir.exists() and not any(made_dir.iterdir()):
            made_dir.rmdir()
    except OSError:
        pass


@mcp.tool()
def update_source(
    source_name: str,
    config: dict[str, Any] | None = None,
    description: str | None = None,
    empty_sync_policy: str | None = None,
) -> dict[str, Any]:
    """Update a source's settings with the same validation as create_source.

    Pass only the keys to change in `config`; a key given as None/empty resets to its default.
    Never pass secret values.

    Returns the same shape as create_source with status "updated", or error/errors.
    """
    project_root = _get_project_root()
    try:
        from dango.ingestion.sources.setup_lifecycle import update_source as _update
        from dango.ingestion.sources.setup_schema import SourceSetupError

        try:
            r = _update(
                project_root,
                source_name,
                config,
                description=description,
                empty_sync_policy=empty_sync_policy,
            )
        except SourceSetupError as e:
            return _service_error(e)
    except Exception as e:  # noqa: BLE001
        return {"error": f"update_source failed: {type(e).__name__}: {e}"}
    return _with_git_warning(_result_dict(r, "updated"), project_root)


@mcp.tool()
def set_source_enabled(source_name: str, enabled: bool) -> dict[str, Any]:
    """Enable or disable a source (disabled sources are skipped by sync).

    Returns dict with: status ("enabled", "disabled" or "unchanged"), source_name, git_warning.
    """
    project_root = _get_project_root()
    try:
        from dango.ingestion.sources.setup_lifecycle import set_source_enabled as _set
        from dango.ingestion.sources.setup_schema import SourceSetupError

        try:
            changed = _set(project_root, source_name, enabled)
        except SourceSetupError as e:
            return _service_error(e)
    except Exception as e:  # noqa: BLE001
        return {"error": f"set_source_enabled failed: {type(e).__name__}: {e}"}
    result = {
        "status": ("enabled" if enabled else "disabled") if changed else "unchanged",
        "source_name": source_name,
    }
    return _with_git_warning(result, project_root) if changed else result


@mcp.tool()
def remove_source(source_name: str, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
    """Remove a source: its sources.yml entry, staging files, config.toml section and monitors.

    Always call with dry_run=True first and show the user downstream_models, monitors_removed
    and files_removed. force=True is required when models depend on the source. Warehouse data
    and .env are not touched (env_vars_matching lists names the user may want to delete).
    """
    project_root = _get_project_root()
    try:
        from dango.ingestion.sources.setup_lifecycle import remove_source as _remove
        from dango.ingestion.sources.setup_schema import SourceSetupError

        try:
            r = _remove(project_root, source_name, force=force, dry_run=dry_run)
        except SourceSetupError as e:
            return _service_error(e)
    except Exception as e:  # noqa: BLE001
        return {"error": f"remove_source failed: {type(e).__name__}: {e}"}
    result = dataclasses.asdict(r)
    if r.files_failed:
        failed = [w for w in r.warnings if w.startswith("Could not remove ")]
        result["error"] = (
            "Source removed from sources.yml, but staging files could not be deleted: "
            + "; ".join(failed)
        )
        result["errors"] = failed
        return _with_git_warning(result, project_root)
    return result if dry_run else _with_git_warning(result, project_root)


@mcp.tool()
def validate_source(source_name: str, check_connectivity: bool = False) -> dict[str, Any]:
    """Check whether a source is ready to sync (read-only; never returns secret values).

    Reports missing settings, unset credentials, and (for file sources) matching files.
    `ready` means the source is configured and its environment variables are set; it does not
    prove an API key or password is valid. With check_connectivity=True it only validates OAuth
    tokens against the provider (API-key/database sources are not contacted: the first
    run_sync is the real test).

    Returns dict with: source_name, type, enabled, ready, issues, files_found, date_warnings
    (ambiguous dates the last sync found in a file source with no date_format set), checks.
    """
    project_root = _get_project_root()
    try:
        from dango.config.helpers import load_config
        from dango.config.models import DataSource
        from dango.ingestion.sources.setup_lifecycle import credential_requirements

        source = load_config(project_root).sources.get_source(source_name)
        if source is None:
            return {"error": f"Source '{source_name}' not found"}
        st = source.type.value
        issues: list[str] = []
        files_found: int | None = None
        block = getattr(source, st, None) if st in DataSource.model_fields else None
        if st in DataSource.model_fields and block is None:
            issues.append(f"{st} config missing — call update_source with the required settings")
        if st in ("local_files", "csv") and block is not None:
            directory = project_root / block.directory
            from dango.ingestion.csv_loader import SUPPORTED_READ_FUNCTIONS

            # glob.glob (not Path.glob) so dotfiles are skipped exactly like the loader
            files_found = (
                sum(
                    1
                    for f in glob.glob(str(directory / block.file_pattern))
                    if Path(f).suffix.lower() in SUPPORTED_READ_FUNCTIONS
                )
                if directory.is_dir()
                else 0
            )
            if files_found == 0:
                issues.append(f"No files matching '{block.file_pattern}' in {block.directory}")
        config_ok = not issues
        cred_issues = [req.detail for req in credential_requirements(project_root, source)]
        issues.extend(cred_issues)
        if check_connectivity:
            issues.extend(_connectivity_issues(st, project_root))
    except Exception as e:  # noqa: BLE001
        # pydantic's str(e) embeds input_value, which can be a pasted secret
        from pydantic import ValidationError

        detail = "invalid config" if isinstance(e, ValidationError) else str(e)
        return {"error": f"validate_source failed: {type(e).__name__}: {detail}"}
    return {
        "source_name": source_name,
        "type": st,
        "enabled": source.enabled,
        "ready": not issues,
        "issues": issues,
        "files_found": files_found,
        "date_warnings": _date_warnings(project_root, source_name),
        "checks": {
            "configuration": config_ok,
            "credentials_present": not cred_issues,
            "connectivity": "oauth_only" if check_connectivity else "not_checked",
        },
    }


def _date_warnings(project_root: Path, source_name: str) -> list[str]:
    from dango.ingestion.csv_date_notices import recent_date_warnings

    return recent_date_warnings(project_root).get(source_name, [])


def _connectivity_issues(source_type: str, project_root: Path) -> list[str]:
    from dango.oauth.validation import validate_before_sync

    try:
        validate_before_sync(source_type, project_root)
    except Exception as e:  # noqa: BLE001
        return [str(getattr(e, "user_message", None) or e)]
    return []
