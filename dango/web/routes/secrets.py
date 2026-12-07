"""dango/web/routes/secrets.py

Secrets and OAuth credential management API for the admin dashboard.

Provides CRUD for environment variables (stored in ``.env`` on the server)
and read/delete for OAuth credentials (stored in ``.dlt/secrets.toml``).
All endpoints require ``config.manage`` permission (admin-only).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import dango
from dango.auth.audit import AuditEvent, log_auth_event
from dango.auth.models import User
from dango.auth.permissions import require_permission
from dango.logging import get_logger
from dango.utils.env_file import env_key_error, parse_env_file
from dango.utils.private_files import apply_private_mode

router = APIRouter(tags=["secrets"])
logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _get_client_ip(request: Request) -> str | None:
    """Extract client IP address from the request."""
    if request.client is not None:
        return request.client.host
    return None


def _mask_value(value: str | None) -> str:
    """Mask a secret value, showing last 4 chars only.

    For values <= 4 chars, return fully masked "****".
    Handles None defensively by returning "****".
    """
    if not value or len(value) <= 4:
        return "****"
    return "****" + value[-4:]


def read_env_file(project_root: Path) -> dict[str, str]:
    """Read and parse the project ``.env`` file.

    Raises:
        ConfigValidationError: The file cannot be read (not UTF-8, unreadable). The app's
            ``DangoError`` handler returns it as a 422 with a fixed message (no path, no raw
            codec text).
    """
    from dango.exceptions import ConfigValidationError
    from dango.utils.project_env import EnvFileError, describe_env_read_error, read_env_text

    try:
        return parse_env_file(read_env_text(project_root / ".env"))
    except EnvFileError as exc:
        logger.warning("secrets_env_unreadable", path=str(exc.path), exc_info=True)
        reason, hint = describe_env_read_error(exc.cause, None)
        message = f"The project .env file cannot be read: {reason} {hint or ''}".strip()
        raise ConfigValidationError(message, context={"path": str(exc.path)}) from exc


def _write_env_file(project_root: Path, env_vars: dict[str, str]) -> None:
    """Make the project ``.env`` hold ``env_vars``, changing only the lines that differ.

    Comments, blank lines, order and every unchanged line stay byte-for-byte; a changed or new
    value is written (quoted as python-dotenv reads it back) and a removed one is dropped. The
    file is replaced atomically and ends up mode 0o600.

    Raises:
        EnvFileError: The file cannot be read or the replacement cannot be written.
    """
    from dango.utils.project_env import set_env_value, unset_env_value

    env_file = project_root / ".env"
    current = read_env_file(project_root)
    for key in current:
        if key not in env_vars:
            unset_env_value(env_file, key)
    for key, value in env_vars.items():
        if current.get(key) != value:
            set_env_value(env_file, key, value, quote_mode="auto")
    if env_file.exists():
        fd = os.open(str(env_file), os.O_RDONLY)
        try:
            apply_private_mode(fd, 0o600)
        finally:
            os.close(fd)


def _try_write_env_file(project_root: Path, env_vars: dict[str, str]) -> JSONResponse | None:
    """Write the ``.env``; a fixed 500 response (nothing from the exception) when it fails."""
    from dango.utils.project_env import EnvFileError

    try:
        _write_env_file(project_root, env_vars)
    except EnvFileError as exc:
        logger.warning("secrets_env_write_failed", path=str(exc.path), exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"message": "The project .env file could not be written."},
        )
    return None


# ---------------------------------------------------------------------------
# GET /api/secrets — list all secrets (masked)
# ---------------------------------------------------------------------------


@router.get("/api/secrets")
async def list_secrets(
    request: Request,
    user: User = Depends(require_permission("config.manage")),
) -> JSONResponse:
    """List all environment variables and OAuth credentials (masked)."""
    project_root: Path = request.app.state.project_root

    # Env vars
    env_vars = read_env_file(project_root)
    env_items: list[dict[str, str]] = [
        {"key": k, "masked_value": _mask_value(v), "source": "env"} for k, v in env_vars.items()
    ]

    # OAuth credentials
    oauth_items: list[dict[str, Any]] = []
    try:
        from dango.oauth.storage import OAuthStorage

        storage = OAuthStorage(project_root)
        for cred in storage.list():
            oauth_items.append(
                {
                    "source_type": cred.source_type,
                    "provider": cred.provider,
                    "identifier": cred.identifier,
                    "connected_at": cred.created_at.isoformat(),
                    "expires_at": cred.expires_at.isoformat() if cred.expires_at else None,
                    "source": "oauth",
                }
            )
    except Exception as exc:
        # No traceback: an exception message can quote .dlt/secrets.toml or a token
        logger.warning("secrets_oauth_list_failed", error_type=type(exc).__name__)

    return JSONResponse(content={"env_vars": env_items, "oauth_credentials": oauth_items})


def _store_env_var(project_root: Path, key: str, value: str) -> tuple[str, JSONResponse | None]:
    """Set one variable: read, change and write the ``.env`` as one transaction.

    Returns ``("updated" | "created", failure response or None)``.
    """
    from dango.config.transaction import config_transaction

    with config_transaction(project_root):  # another writer's key is kept, not undone
        env_vars = read_env_file(project_root)
        action = "updated" if key in env_vars else "created"
        env_vars[key] = value
        return action, _try_write_env_file(project_root, env_vars)


def _drop_env_var(project_root: Path, key: str) -> tuple[bool, JSONResponse | None]:
    """Remove one variable in one transaction. Returns (it existed, failure response or None)."""
    from dango.config.transaction import config_transaction

    with config_transaction(project_root):
        env_vars = read_env_file(project_root)
        if key not in env_vars:
            return False, None
        del env_vars[key]
        return True, _try_write_env_file(project_root, env_vars)


# ---------------------------------------------------------------------------
# POST /api/secrets — add/update an env var
# ---------------------------------------------------------------------------


@router.post("/api/secrets")
async def set_secret(
    request: Request,
    user: User = Depends(require_permission("config.manage")),
) -> JSONResponse:
    """Add or update an environment variable."""
    try:
        body: dict[str, Any] = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"message": "Invalid JSON body."})

    key = body.get("key", "").strip()
    value = body.get("value", "")
    if not key:
        return JSONResponse(status_code=400, content={"message": "Key is required."})
    key_error = env_key_error(key)
    if key_error:
        return JSONResponse(status_code=400, content={"message": key_error})
    if not isinstance(value, str):
        return JSONResponse(status_code=400, content={"message": "Value must be a string."})

    project_root: Path = request.app.state.project_root
    action, failed = await run_in_threadpool(_store_env_var, project_root, key, value)
    if failed is not None:
        return failed

    log_auth_event(
        AuditEvent.SECRET_SET,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
        details={"key": key, "action": action},
    )

    return JSONResponse(
        status_code=200,
        content={"message": f"Environment variable {action}.", "key": key},
    )


# ---------------------------------------------------------------------------
# DELETE /api/secrets/{key} — remove an env var
# ---------------------------------------------------------------------------


@router.delete("/api/secrets/{key}")
async def delete_secret(
    key: str,
    request: Request,
    user: User = Depends(require_permission("config.manage")),
) -> JSONResponse:
    """Delete an environment variable."""
    project_root: Path = request.app.state.project_root
    found, failed = await run_in_threadpool(_drop_env_var, project_root, key)
    if not found:
        return JSONResponse(status_code=404, content={"message": f"Key '{key}' not found."})
    if failed is not None:
        return failed

    log_auth_event(
        AuditEvent.SECRET_DELETED,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
        details={"key": key},
    )

    return JSONResponse(status_code=200, content={"message": f"Deleted '{key}'."})


# ---------------------------------------------------------------------------
# GET /api/secrets/oauth — list OAuth credential status
# ---------------------------------------------------------------------------


@router.get("/api/secrets/oauth")
async def list_oauth_credentials(
    request: Request,
    user: User = Depends(require_permission("config.manage")),
) -> JSONResponse:
    """List OAuth credential status for connected data sources."""
    project_root: Path = request.app.state.project_root
    items: list[dict[str, Any]] = []

    try:
        from dango.oauth.storage import OAuthStorage
        from dango.oauth.validation import validate_token

        storage = OAuthStorage(project_root)
        creds_list = list(storage.list())
        for cred in creds_list:
            items.append(
                {
                    "source_type": cred.source_type,
                    "provider": cred.provider,
                    "identifier": cred.identifier,
                    "account_info": cred.account_info,
                    "connected_at": cred.created_at.isoformat(),
                    "expires_at": cred.expires_at.isoformat() if cred.expires_at else None,
                    "is_expired": cred.is_expired(),
                    "days_until_expiry": cred.days_until_expiry(),
                    "valid": None,
                    "error": None,
                    "error_code": None,
                }
            )
        # Validate all tokens in parallel
        results = await asyncio.gather(
            *[asyncio.to_thread(validate_token, cred) for cred in creds_list]
        )
        for item, result in zip(items, results, strict=True):
            item["valid"] = result.valid
            item["error"] = result.message if not result.valid else None
            item["error_code"] = result.error_code
    except Exception as exc:
        # No traceback: an exception message can quote .dlt/secrets.toml or a token
        logger.warning("secrets_oauth_list_failed", error_type=type(exc).__name__)

    return JSONResponse(content=items)


# ---------------------------------------------------------------------------
# DELETE /api/secrets/oauth/{source_type} — disconnect OAuth
# ---------------------------------------------------------------------------


@router.delete("/api/secrets/oauth/{source_type}")
async def disconnect_oauth(
    source_type: str,
    request: Request,
    user: User = Depends(require_permission("config.manage")),
) -> JSONResponse:
    """Disconnect OAuth credentials for a data source."""
    project_root: Path = request.app.state.project_root

    try:
        from dango.oauth.storage import OAuthStorage

        storage = OAuthStorage(project_root)
        if not storage.exists(source_type):
            return JSONResponse(
                status_code=404,
                content={"message": f"No OAuth credentials for '{source_type}'."},
            )

        # delete() reports its own failures by returning False rather than raising
        deleted = storage.delete(source_type)
        if not deleted:
            logger.warning("secrets_oauth_disconnect_failed", source_type=source_type)
    except Exception as exc:
        # No traceback: a TOML parse error quotes .dlt/secrets.toml
        logger.warning(
            "secrets_oauth_disconnect_failed",
            source_type=source_type,
            error_type=type(exc).__name__,
        )
        deleted = False
    if not deleted:
        return JSONResponse(
            status_code=500,
            content={"message": "Failed to disconnect OAuth credentials."},
        )

    log_auth_event(
        AuditEvent.OAUTH_SOURCE_DISCONNECTED,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
        details={"source_type": source_type},
    )

    return JSONResponse(
        status_code=200,
        content={"message": f"Disconnected OAuth for '{source_type}'."},
    )


# ---------------------------------------------------------------------------
# GET /settings/secrets — admin secrets page
# ---------------------------------------------------------------------------


@router.get("/settings/secrets")
async def secrets_page(
    request: Request,
    user: User = Depends(require_permission("config.manage")),
) -> HTMLResponse:
    """Render the admin secrets management page."""
    from dango.web.routes.ui import _render_template

    return _render_template(
        request,
        "secrets.html",
        {
            "version": dango.__version__,
            "current_page": "settings",
            "subtitle": "Secrets & Credentials",
        },
    )


# ---------------------------------------------------------------------------
# GET /settings/variables — legacy redirect to /settings/secrets
# ---------------------------------------------------------------------------


@router.get("/settings/variables")
async def variables_redirect(
    user: User = Depends(require_permission("config.manage")),
) -> RedirectResponse:
    """Redirect legacy variables page to secrets page."""
    return RedirectResponse(url="/settings/secrets", status_code=301)
