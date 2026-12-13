"""dango/web/routes/auth.py

API endpoints and page routes for user authentication.

Provides login/logout, session management, API key CRUD, password changes,
and renders the login and change-password pages. All endpoints use the
auth database resolved from the application's project root.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import ValidationError

from dango.auth.admin import get_auth_db_path
from dango.auth.audit import AuditEvent, log_auth_event
from dango.auth.database import (
    get_session_by_token,
    get_user_by_email,
    get_user_by_invite_token_hash,
    get_user_by_oauth,
    list_user_api_keys,
    list_user_sessions,
    update_user,
)
from dango.auth.lockout import check_account_locked, record_failed_login, reset_failed_logins
from dango.auth.models import User, UserResponse, UserUpdate
from dango.auth.oauth_login import (
    OAuthLoginError,
    OAuthUserInfo,
    generate_oauth_state,
    get_provider,
)
from dango.auth.password_gate import PasswordCheck, check_current_password
from dango.auth.password_reset import reset_user_password
from dango.auth.security import (
    check_password_strength,
    hash_password,
    hash_token,
    set_password,
    verify_password,
)
from dango.auth.sessions import (
    DEFAULT_PARTIAL_SESSION_TIMEOUT_MINUTES,
    DEFAULT_SESSION_MAX_DAYS,
    ENROLLMENT_SESSION_TIMEOUT_MINUTES,
    create_api_key,
    create_session,
    invalidate_session,
    revoke_api_key,
)
from dango.config.models import AuthConfig, OAuthProviderConfig
from dango.logging import get_logger
from dango.web.middleware.auth import COOKIE_NAME, is_secure_request
from dango.web.middleware.enrollment import ENROLLMENT_PAGE
from dango.web.models import (
    AcceptInviteRequest,
    ApiKeyCreateResponse,
    ApiKeyResponse,
    ChangePasswordRequest,
    CreateApiKeyRequest,
    LoginRequest,
    SessionResponse,
)
from dango.web.routes.auth_checks import locked_response
from dango.web.routes.websocket import ws_manager

router = APIRouter(tags=["auth"])
logger = get_logger(__name__)

# Pre-computed dummy hash: equalizes bcrypt timing for unknown/inactive emails.
_DUMMY_PASSWORD_HASH = hash_password("timing_equalization_dummy")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _get_db_path(request: Request) -> Path:
    """Resolve the auth database path from the application state."""
    project_root: Path = request.app.state.project_root
    return get_auth_db_path(project_root)


def _get_current_user(request: Request) -> User | None:
    """Return the authenticated user from request state, or None."""
    return getattr(request.state, "user", None)


def _get_client_ip(request: Request) -> str | None:
    """Extract client IP address from the request."""
    if request.client is not None:
        return request.client.host
    return None


def _get_user_agent(request: Request) -> str | None:
    """Extract User-Agent header from the request."""
    return request.headers.get("user-agent")


def _set_session_cookie(
    response: JSONResponse | RedirectResponse,
    token: str,
    request: Request,
    *,
    max_age_seconds: int,
) -> None:
    """Set the session cookie on a response with appropriate security flags."""
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        path="/",
        httponly=True,
        samesite="lax",
        secure=is_secure_request(request.scope),
        max_age=max_age_seconds,
    )


def _requires_2fa_enrollment(auth_config: AuthConfig | None, user: User) -> bool:
    """True when ``auth.require_2fa`` is on and *user* has not set up TOTP yet."""
    return auth_config is not None and auth_config.require_2fa and not user.totp_enabled


def _start_enrollment_session(
    request: Request,
    db_path: Path,
    user: User,
    response: JSONResponse | RedirectResponse,
    password_hash: str | None = None,
) -> None:
    """Give *response* an enrollment-only (partial) session cookie for *user*.

    *password_hash*: the hash the password was checked against (see ``create_session``); None
    for an OAuth sign-in.

    The full session, the last-login stamp, the login audit event and the Metabase bridge all
    wait until the user has verified TOTP (``/api/auth/2fa/verify-setup``).
    """
    raw_token, _session = create_session(
        db_path,
        user.id,
        ip_address=_get_client_ip(request),
        user_agent=_get_user_agent(request),
        is_partial=True,
        partial_timeout_minutes=ENROLLMENT_SESSION_TIMEOUT_MINUTES,
        password_hash=password_hash,
    )
    _set_session_cookie(
        response, raw_token, request, max_age_seconds=ENROLLMENT_SESSION_TIMEOUT_MINUTES * 60
    )


async def _bridge_metabase_session(
    user: User,
    request: Request,
    response: JSONResponse | RedirectResponse,
    *,
    log_context: str = "login",
) -> None:
    """Bridge the Metabase session cookie onto *response*.

    Lazy-imports ``bridge_metabase_login`` so the module loads even when
    ``httpx`` is not installed.  Failures are silently logged — Metabase
    being down must never block a Dango login.
    """
    try:
        from dango.auth.metabase_bridge import bridge_metabase_login

        project_root: Path = request.app.state.project_root
        mb_session = await bridge_metabase_login(user, project_root)
        if mb_session is not None:
            response.set_cookie(
                key="metabase.SESSION",
                value=mb_session,
                path="/",
                httponly=True,
                samesite="lax",
                secure=is_secure_request(request.scope),
            )
    except Exception:
        logger.debug("metabase_bridge_%s_failed", log_context, exc_info=True)


def _get_auth_config(request: Request) -> AuthConfig | None:
    """Load AuthConfig from project config (warns and falls back safely when invalid)."""
    from dango.config.auth_loading import load_auth_config_safe

    project_root: Path = request.app.state.project_root
    return load_auth_config_safe(project_root)


def _get_current_token_hash(request: Request) -> str | None:
    """Hash the current session cookie to identify the active session."""
    cookie_token = request.cookies.get(COOKIE_NAME)
    if cookie_token is None:
        return None
    return hash_token(cookie_token)


def _get_oauth_config(request: Request) -> dict[str, OAuthProviderConfig]:
    """Load OAuth provider configs from project config."""
    auth_config = _get_auth_config(request)
    if auth_config is None:
        return {}
    return auth_config.oauth_providers


def _build_redirect_uri(request: Request, provider_name: str) -> str:
    """Build the OAuth callback URL for a provider."""
    scheme = request.url.scheme
    host = request.headers.get("host", "localhost:8800")
    return f"{scheme}://{host}/api/auth/oauth/{provider_name}/callback"


def _login_error_redirect(message: str) -> RedirectResponse:
    """Redirect to login page with an error message in query params."""
    return RedirectResponse(url=f"/login?error={quote(message)}", status_code=302)


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------


@router.post("/api/auth/login")
async def login(request: Request) -> JSONResponse:
    """Authenticate a user with email and password."""
    db_path = _get_db_path(request)
    try:
        body = await request.json()
        login_data = LoginRequest(**body)
    except (ValueError, ValidationError):
        return JSONResponse(status_code=400, content={"message": "Invalid request body"})
    ip = _get_client_ip(request)

    # Load lockout config
    auth_config = _get_auth_config(request)
    max_attempts = 5
    lockout_minutes = 15
    session_max_days = DEFAULT_SESSION_MAX_DAYS
    if auth_config is not None:
        max_attempts = auth_config.lockout.max_attempts
        lockout_minutes = auth_config.lockout.lockout_minutes
        session_max_days = auth_config.session_max_days

    # Check lockout
    is_locked, remaining = check_account_locked(db_path, login_data.email, client_ip=ip)
    if is_locked:
        return JSONResponse(
            status_code=423,
            content={
                "message": "Account is temporarily locked",
                "remaining_seconds": remaining,
            },
        )

    # Look up user
    user = get_user_by_email(db_path, login_data.email)
    if user is None:
        # Equalize timing: run bcrypt even for unknown emails
        verify_password("dummy", _DUMMY_PASSWORD_HASH)
        locked, remaining = record_failed_login(
            db_path,
            login_data.email,
            client_ip=ip,
            max_attempts=max_attempts,
            lockout_minutes=lockout_minutes,
        )
        log_auth_event(AuditEvent.LOGIN_FAILURE, email=login_data.email, ip=ip)
        if locked:
            return JSONResponse(
                status_code=423,
                content={
                    "message": "Account is temporarily locked",
                    "remaining_seconds": remaining,
                },
            )
        return JSONResponse(status_code=400, content={"message": "Invalid email or password"})

    # Check active — use same path as unknown email to prevent enumeration
    if not user.is_active:
        verify_password("dummy", _DUMMY_PASSWORD_HASH)
        locked, remaining = record_failed_login(
            db_path,
            login_data.email,
            client_ip=ip,
            max_attempts=max_attempts,
            lockout_minutes=lockout_minutes,
        )
        log_auth_event(AuditEvent.LOGIN_FAILURE, user_id=user.id, email=login_data.email, ip=ip)
        if locked:
            return JSONResponse(
                status_code=423,
                content={
                    "message": "Account is temporarily locked",
                    "remaining_seconds": remaining,
                },
            )
        return JSONResponse(status_code=400, content={"message": "Invalid email or password"})

    # Verify password
    if user.password_hash is None or not verify_password(login_data.password, user.password_hash):
        locked, remaining = record_failed_login(
            db_path,
            login_data.email,
            client_ip=ip,
            max_attempts=max_attempts,
            lockout_minutes=lockout_minutes,
        )
        log_auth_event(AuditEvent.LOGIN_FAILURE, user_id=user.id, email=login_data.email, ip=ip)
        if locked:
            return JSONResponse(
                status_code=423,
                content={
                    "message": "Account is temporarily locked",
                    "remaining_seconds": remaining,
                },
            )
        return JSONResponse(status_code=400, content={"message": "Invalid email or password"})

    # Success
    reset_failed_logins(db_path, login_data.email, client_ip=ip)

    # Password rotation check
    if auth_config is not None and auth_config.password_max_age_days > 0:
        if user.password_changed_at is not None:
            age = datetime.now(timezone.utc) - user.password_changed_at
            if age > timedelta(days=auth_config.password_max_age_days):
                update_user(db_path, user.id, UserUpdate(must_change_password=True))
                user.must_change_password = True

    # 2FA required — create partial session
    if user.totp_enabled:
        raw_token, _session = create_session(
            db_path,
            user.id,
            ip_address=ip,
            user_agent=_get_user_agent(request),
            is_partial=True,
            password_hash=user.password_hash,
        )
        response = JSONResponse(content={"requires_2fa": True})
        _set_session_cookie(
            response,
            raw_token,
            request,
            max_age_seconds=DEFAULT_PARTIAL_SESSION_TIMEOUT_MINUTES * 60,
        )
        return response

    # Admin requires 2FA but the user has not set it up: enrollment-only session, no full access
    if _requires_2fa_enrollment(auth_config, user):
        response = JSONResponse(
            content={
                "requires_2fa_setup": True,
                "must_change_password": user.must_change_password,
            }
        )
        _start_enrollment_session(request, db_path, user, response, user.password_hash)
        return response

    raw_token, _session = create_session(
        db_path,
        user.id,
        ip_address=ip,
        user_agent=_get_user_agent(request),
        session_max_days=session_max_days,
        password_hash=user.password_hash,
    )
    update_user(db_path, user.id, UserUpdate(last_login=datetime.now(timezone.utc)))
    log_auth_event(AuditEvent.LOGIN_SUCCESS, user_id=user.id, email=user.email, ip=ip)

    user_response = UserResponse.model_validate(user)
    response = JSONResponse(
        content={
            "user": user_response.model_dump(mode="json"),
            "must_change_password": user.must_change_password,
            "requires_2fa_setup": False,
        }
    )
    _set_session_cookie(response, raw_token, request, max_age_seconds=session_max_days * 86400)
    await _bridge_metabase_session(user, request, response)

    return response


@router.post("/api/auth/logout")
async def logout(request: Request) -> JSONResponse:
    """Invalidate the current session and clear cookies."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"message": "Not authenticated"})

    db_path = _get_db_path(request)

    # Find and invalidate current session
    cookie_token = request.cookies.get(COOKIE_NAME)
    if cookie_token:
        token_hash = hash_token(cookie_token)
        session = get_session_by_token(db_path, token_hash)
        if session:
            invalidate_session(db_path, session.id)
    ws_manager.request_recheck(user.id)

    # Invalidate Metabase session (server-side)
    mb_session_id = request.cookies.get("metabase.SESSION")
    if mb_session_id:
        try:
            from dango.auth.metabase_bridge import bridge_metabase_logout

            project_root: Path = request.app.state.project_root
            await bridge_metabase_logout(mb_session_id, project_root)
        except Exception:
            logger.debug("metabase_bridge_on_logout_failed", exc_info=True)

    log_auth_event(
        AuditEvent.LOGOUT,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
    )

    response = JSONResponse(content={"success": True})
    response.delete_cookie(COOKIE_NAME, path="/")
    response.delete_cookie("metabase.SESSION", path="/")
    return response


@router.get("/api/auth/me")
async def me(request: Request) -> JSONResponse:
    """Return the current user or auth-disabled indicator."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(content={"auth_enabled": False})
    user_response = UserResponse.model_validate(user)
    return JSONResponse(content=user_response.model_dump(mode="json"))


@router.post("/api/auth/change-password")
async def change_password(request: Request) -> JSONResponse:
    """Change the current user's password."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"message": "Not authenticated"})

    db_path = _get_db_path(request)
    try:
        body = await request.json()
        data = ChangePasswordRequest(**body)
    except (ValueError, ValidationError):
        return JSONResponse(status_code=400, content={"message": "Invalid request body"})

    # Verify current password (a wrong answer counts as a failed login for the account)
    checked = check_current_password(
        db_path,
        user,
        data.current_password,
        client_ip=_get_client_ip(request),
        auth_config=_get_auth_config(request),
    )
    if checked.check is PasswordCheck.LOCKED:
        return locked_response(checked.remaining_seconds)
    if checked.check is not PasswordCheck.OK:
        return JSONResponse(status_code=400, content={"message": "Current password is incorrect"})

    # Check new password strength
    issues = check_password_strength(data.new_password, email=user.email)
    if issues:
        return JSONResponse(
            status_code=400, content={"message": "Password is too weak", "issues": issues}
        )

    # Prevent reuse of same password
    if user.password_hash is not None and verify_password(data.new_password, user.password_hash):
        return JSONResponse(
            status_code=400,
            content={"message": "New password must be different from current password"},
        )

    # One transaction: set the password, clear must_change_password, record the change time, and
    # end all sessions and API keys (a credential that was captured before the change must not
    # outlive it). Either everything is saved or nothing is.
    try:
        new_hash = hash_password(data.new_password)
        reset_user_password(db_path, user.id, new_hash, must_change_password=False)
    except Exception:
        logger.exception("password_change_failed", user_id=user.id)
        return JSONResponse(
            status_code=500,
            content={"message": "The password was not changed. Nothing was changed; try again."},
        )
    ws_manager.request_recheck(user.id)

    auth_config = _get_auth_config(request)
    session_max_days = auth_config.session_max_days if auth_config else DEFAULT_SESSION_MAX_DAYS

    log_auth_event(
        AuditEvent.PASSWORD_CHANGE,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
    )

    response = JSONResponse(content={"success": True})
    if getattr(request.state, "session_partial", False) is True:
        # Changing the password does not finish 2FA enrollment: stay enrollment-only
        _start_enrollment_session(request, db_path, user, response, new_hash)
        return response
    raw_token, _session = create_session(
        db_path,
        user.id,
        ip_address=_get_client_ip(request),
        user_agent=_get_user_agent(request),
        session_max_days=session_max_days,
        password_hash=new_hash,
    )
    _set_session_cookie(response, raw_token, request, max_age_seconds=session_max_days * 86400)
    return response


@router.get("/api/auth/sessions")
async def list_sessions(request: Request) -> JSONResponse:
    """List the current user's active sessions."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"message": "Not authenticated"})

    db_path = _get_db_path(request)
    sessions = list_user_sessions(db_path, user.id, active_only=True)
    current_hash = _get_current_token_hash(request)

    result: list[dict[str, Any]] = []
    for s in sessions:
        if s.is_partial:
            continue
        resp = SessionResponse(
            id=s.id,
            created_at=s.created_at,
            last_activity=s.last_activity,
            ip_address=s.ip_address,
            user_agent=s.user_agent,
            is_current=s.token_hash == current_hash,
        )
        result.append(resp.model_dump(mode="json"))

    return JSONResponse(content=result)


@router.delete("/api/auth/sessions/{session_id}")
async def revoke_session(session_id: str, request: Request) -> JSONResponse:
    """Revoke a specific session (not the current one)."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"message": "Not authenticated"})

    db_path = _get_db_path(request)

    # Ownership check
    sessions = list_user_sessions(db_path, user.id, active_only=True)
    target = None
    for s in sessions:
        if s.id == session_id:
            target = s
            break

    if target is None:
        return JSONResponse(status_code=404, content={"message": "Session not found"})

    # Cannot revoke current session — use logout instead
    current_hash = _get_current_token_hash(request)
    if target.token_hash == current_hash:
        return JSONResponse(
            status_code=400, content={"message": "Cannot revoke current session. Use logout."}
        )

    invalidate_session(db_path, session_id)
    ws_manager.request_recheck(user.id)
    log_auth_event(
        AuditEvent.SESSION_EXPIRED,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
        details={"session_id": session_id, "scope": "own"},
    )
    return JSONResponse(content={"success": True})


@router.post("/api/auth/api-keys")
async def create_key(request: Request) -> JSONResponse:
    """Create a new API key. The full key is returned only once."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"message": "Not authenticated"})

    db_path = _get_db_path(request)
    try:
        body = await request.json()
        data = CreateApiKeyRequest(**body)
    except (ValueError, ValidationError):
        return JSONResponse(status_code=400, content={"message": "Invalid request body"})

    # A session alone must not mint a long-lived credential: ask for the password again.
    # An account with no password (OAuth sign-in) was authenticated by its provider.
    if user.password_hash is not None:
        checked = check_current_password(
            db_path,
            user,
            data.current_password,
            client_ip=_get_client_ip(request),
            auth_config=_get_auth_config(request),
        )
        if checked.check is PasswordCheck.LOCKED:
            return locked_response(checked.remaining_seconds)
        if checked.check is not PasswordCheck.OK:
            return JSONResponse(
                status_code=400, content={"message": "Current password is incorrect"}
            )

    raw_key, api_key = create_api_key(db_path, user.id, data.name, expires_at=data.expires_at)

    log_auth_event(
        AuditEvent.API_KEY_CREATED,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
        details={"name": data.name},
    )

    resp = ApiKeyCreateResponse(
        id=api_key.id,
        name=api_key.name,
        key_prefix=api_key.key_prefix,
        created_at=api_key.created_at,
        last_used_at=api_key.last_used_at,
        expires_at=api_key.expires_at,
        key=raw_key,
    )
    return JSONResponse(content=resp.model_dump(mode="json"))


@router.get("/api/auth/api-keys")
async def list_keys(request: Request) -> JSONResponse:
    """List the current user's active API keys (prefix only, not full keys)."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"message": "Not authenticated"})

    db_path = _get_db_path(request)
    keys = list_user_api_keys(db_path, user.id, active_only=True)

    result: list[dict[str, Any]] = []
    for k in keys:
        resp = ApiKeyResponse(
            id=k.id,
            name=k.name,
            key_prefix=k.key_prefix,
            created_at=k.created_at,
            last_used_at=k.last_used_at,
            expires_at=k.expires_at,
        )
        result.append(resp.model_dump(mode="json"))

    return JSONResponse(content=result)


@router.delete("/api/auth/api-keys/{key_id}")
async def revoke_key(key_id: str, request: Request) -> JSONResponse:
    """Revoke an API key."""
    user = _get_current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"message": "Not authenticated"})

    db_path = _get_db_path(request)

    # Ownership check
    keys = list_user_api_keys(db_path, user.id, active_only=True)
    found = any(k.id == key_id for k in keys)
    if not found:
        return JSONResponse(status_code=404, content={"message": "API key not found"})

    revoke_api_key(db_path, key_id)
    ws_manager.request_recheck(user.id)

    log_auth_event(
        AuditEvent.API_KEY_REVOKED,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
        details={"key_id": key_id},
    )

    return JSONResponse(content={"success": True})


# ---------------------------------------------------------------------------
# Invite acceptance
# ---------------------------------------------------------------------------


@router.post("/api/auth/accept-invite")
async def accept_invite(request: Request) -> JSONResponse:
    """Accept an invite link and set a password."""
    db_path = _get_db_path(request)
    try:
        body = await request.json()
        data = AcceptInviteRequest(**body)
    except (ValueError, ValidationError):
        return JSONResponse(status_code=400, content={"message": "Invalid request body"})

    # Hash the token and look up the user
    token_hash = hash_token(data.token)
    user = get_user_by_invite_token_hash(db_path, token_hash)

    invalid_msg = "This invite link is invalid or has expired"
    if user is None:
        return JSONResponse(status_code=400, content={"message": invalid_msg})

    # Check expiry
    if user.invite_expires_at is None or user.invite_expires_at <= datetime.now(timezone.utc):
        return JSONResponse(status_code=400, content={"message": invalid_msg})

    # Validate password strength
    issues = check_password_strength(data.password, email=user.email)
    if issues:
        return JSONResponse(
            status_code=400,
            content={"message": "Password is too weak", "issues": issues},
        )

    # Set password and clear invite fields
    set_password(user.email, data.password, db_path)
    update_user(
        db_path,
        user.id,
        UserUpdate(
            invite_token_hash=None,
            invite_expires_at=None,
        ),
    )

    log_auth_event(
        AuditEvent.INVITE_ACCEPTED,
        user_id=user.id,
        email=user.email,
        ip=_get_client_ip(request),
    )

    return JSONResponse(content={"message": "Password set successfully"})


# ---------------------------------------------------------------------------
# OAuth social login
# ---------------------------------------------------------------------------


@router.get("/api/auth/oauth/{provider_name}/login")
async def oauth_login(provider_name: str, request: Request) -> RedirectResponse:
    """Redirect the user to the OAuth provider's authorization page."""
    oauth_configs = _get_oauth_config(request)
    provider_config = oauth_configs.get(provider_name)
    if provider_config is None:
        return _login_error_redirect(f"OAuth provider '{provider_name}' is not configured")

    try:
        provider = get_provider(provider_name, provider_config)
    except OAuthLoginError:
        return _login_error_redirect(f"OAuth provider '{provider_name}' is not configured")

    state = generate_oauth_state()
    redirect_uri = _build_redirect_uri(request, provider_name)
    auth_url = provider.get_authorization_url(redirect_uri, state)

    response = RedirectResponse(url=auth_url, status_code=302)
    response.set_cookie(
        key="dango_oauth_state",
        value=state,
        path="/api/auth/oauth/",
        httponly=True,
        samesite="lax",
        max_age=600,
        secure=is_secure_request(request.scope),
    )
    return response


@router.get("/api/auth/oauth/{provider_name}/callback")
async def oauth_callback(provider_name: str, request: Request) -> RedirectResponse:
    """Handle the OAuth callback from the provider."""
    # Check for provider-side error
    error_param = request.query_params.get("error")
    if error_param:
        return _login_error_redirect("Login was cancelled or denied by the provider")

    # Validate required params
    code = request.query_params.get("code")
    state = request.query_params.get("state")
    if not code or not state:
        return _login_error_redirect("Invalid OAuth callback (missing code or state)")

    # CSRF: validate state matches cookie
    cookie_state = request.cookies.get("dango_oauth_state")
    if not cookie_state or cookie_state != state:
        return _login_error_redirect("OAuth state mismatch (possible CSRF)")

    # Exchange code for user info
    oauth_configs = _get_oauth_config(request)
    provider_config = oauth_configs.get(provider_name)
    if provider_config is None:
        return _login_error_redirect(f"OAuth provider '{provider_name}' is not configured")

    try:
        provider = get_provider(provider_name, provider_config)
        redirect_uri = _build_redirect_uri(request, provider_name)
        user_info = await provider.exchange_code(code, redirect_uri)
    except OAuthLoginError as exc:
        logger.warning("oauth_exchange_failed", provider=provider_name, error=str(exc))
        return _login_error_redirect("Failed to complete OAuth login")

    # Resolve user and create session
    response = await _resolve_oauth_user(request, user_info)
    response.delete_cookie("dango_oauth_state", path="/api/auth/oauth/")
    return response


async def _resolve_oauth_user(
    request: Request,
    user_info: OAuthUserInfo,
) -> RedirectResponse:
    """Resolve an OAuth user to a local account and create a session.

    Resolution order:
    1. Exact match by ``oauth_provider`` + ``oauth_id`` → login.
    2. Match by email with no existing OAuth link → auto-link and login.
    3. Match by email linked to a *different* provider → reject.
    4. No match → reject (admin must pre-create the user).
    """

    db_path = _get_db_path(request)
    ip = _get_client_ip(request)

    # 1. Look up by OAuth identity
    user = get_user_by_oauth(db_path, user_info.provider, user_info.provider_id)

    need_auto_link = False
    if user is None:
        # 2. Look up by email
        user = get_user_by_email(db_path, user_info.email)
        if user is not None:
            if user.oauth_provider is not None and user.oauth_provider != user_info.provider:
                # 3. Already linked to a different provider
                log_auth_event(
                    AuditEvent.LOGIN_FAILURE,
                    user_id=user.id,
                    email=user_info.email,
                    ip=ip,
                    details={"provider": user_info.provider, "reason": "different_provider_linked"},
                )
                return _login_error_redirect(
                    "This email is already linked to a different login provider"
                )
            need_auto_link = True

    if user is None:
        # 4. No account found
        log_auth_event(
            AuditEvent.LOGIN_FAILURE,
            email=user_info.email,
            ip=ip,
            details={"provider": user_info.provider, "reason": "no_account"},
        )
        return _login_error_redirect("No account found for this email. Contact your administrator.")

    # Check active before any writes
    if not user.is_active:
        log_auth_event(
            AuditEvent.LOGIN_FAILURE,
            user_id=user.id,
            email=user_info.email,
            ip=ip,
            details={"provider": user_info.provider, "reason": "inactive"},
        )
        return _login_error_redirect("Your account has been deactivated")

    # Auto-link after all validation passes
    if need_auto_link:
        update_user(
            db_path,
            user.id,
            UserUpdate(
                oauth_provider=user_info.provider,
                oauth_id=user_info.provider_id,
            ),
        )
        logger.info(
            "oauth_account_linked",
            user_id=user.id,
            email=user.email,
            provider=user_info.provider,
        )

    # Success — create session
    # Note: password_max_age_days is not checked here because OAuth users
    # may not have a password. If a user has both, they can bypass rotation
    # by logging in via OAuth — acceptable for v1 (rotation is advisory).
    reset_failed_logins(db_path, user.email, client_ip=ip)
    auth_config = _get_auth_config(request)
    session_max_days = auth_config.session_max_days if auth_config else DEFAULT_SESSION_MAX_DAYS

    # 2FA required — create partial session (mirrors password login)
    if user.totp_enabled:
        raw_token, _session = create_session(
            db_path,
            user.id,
            ip_address=ip,
            user_agent=_get_user_agent(request),
            is_partial=True,
        )
        response = RedirectResponse(url="/login?requires_2fa=true", status_code=302)
        _set_session_cookie(
            response,
            raw_token,
            request,
            max_age_seconds=DEFAULT_PARTIAL_SESSION_TIMEOUT_MINUTES * 60,
        )
        return response

    # Admin requires 2FA but the user has not set it up: enrollment-only session
    if _requires_2fa_enrollment(auth_config, user):
        response = RedirectResponse(url=ENROLLMENT_PAGE, status_code=302)
        _start_enrollment_session(request, db_path, user, response)
        return response

    raw_token, _session = create_session(
        db_path,
        user.id,
        ip_address=ip,
        user_agent=_get_user_agent(request),
        session_max_days=session_max_days,
    )
    update_user(db_path, user.id, UserUpdate(last_login=datetime.now(timezone.utc)))
    log_auth_event(
        AuditEvent.LOGIN_SUCCESS,
        user_id=user.id,
        email=user.email,
        ip=ip,
        details={"provider": user_info.provider},
    )

    target = "/setup" if user.must_change_password else "/"
    response = RedirectResponse(url=target, status_code=302)
    _set_session_cookie(response, raw_token, request, max_age_seconds=session_max_days * 86400)

    await _bridge_metabase_session(user, request, response, log_context="oauth_login")

    return response
