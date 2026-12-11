"""dango/web/middleware/auth.py

Pure ASGI middleware for request authentication.

Extracts session cookies or API key Bearer tokens from incoming requests,
validates them against the auth database, enforces CSRF protection for
cookie-authenticated state-changing requests, and populates
``scope["state"]["user"]`` for downstream route handlers and the
``require_permission()`` dependency.

Auth can be toggled via ``.dango/auth.yml``; when disabled, all requests
pass through with ``user=None``.  Once ``auth.db`` exists, a file without a
usable ``enabled`` value (see ``signin_stays_on``), or one removed while the
server runs, does not disable auth.  Public routes (login page, health
endpoints, static assets) always bypass authentication.

Fail-closed rules: an unreadable ``auth.yml`` counts as "auth enabled"
whenever ``auth.db`` exists or the process runs on a cloud server, and that
error result is never cached.  ``scope["state"]["auth_disabled"]`` is True
only when the toggle was read successfully as disabled on a local (non-cloud)
process for a local same-origin request (loopback peer, local Host);
``require_permission()`` relies on it.

WebSocket scopes are authenticated here too (same credentials as HTTP, no
CSRF check), after a same-origin check on the ``Origin`` header.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dango.auth import sessions
from dango.auth.admin import (
    get_auth_config_path,
    get_auth_db_path,
    is_auth_enabled,
    signin_stays_on,
)
from dango.auth.models import User
from dango.config.helpers import is_running_on_cloud
from dango.logging import get_logger
from dango.web.middleware.enrollment import (
    ENROLLMENT_PAGE,
    enrollment_allows,
    enrollment_user,
)
from dango.web.middleware.origin import is_local_request, is_same_origin
from dango.web.middleware.responses import (
    make_401_json,
    make_403_json,
    make_503_json,
    make_redirect_response,
)

logger = get_logger(__name__)

# ASGI type aliases (matches rate_limit.py)
Scope = dict[str, Any]
Receive = Any  # ASGI receive callable
Send = Any  # ASGI send callable

# ---------------------------------------------------------------------------
# Cookie / session constants
# ---------------------------------------------------------------------------

COOKIE_NAME: str = "dango_session"
"""Name of the session cookie set by the login endpoint."""

# ---------------------------------------------------------------------------
# Auth toggle cache — avoids filesystem read on every request
# ---------------------------------------------------------------------------

_AUTH_TOGGLE_CACHE_TTL: float = 5.0  # seconds

# ---------------------------------------------------------------------------
# Public routes — never require authentication
# ---------------------------------------------------------------------------

# NOTE: /api/status, /api/watcher/status, /api/health/platform are
# intentionally NOT public — they expose detailed system information.
# Only /api/health (basic load-balancer probe) is unauthenticated.
# Similarly, /dbt-docs/ and its JSON assets (/manifest.json,
# /catalog.json) require auth and dbt.view (routes/dbt.py): it is project data.

# fmt: off
_PUBLIC_EXACT: frozenset[str] = frozenset({
    "/api/auth/login",
    "/api/auth/2fa/verify",
    "/api/auth/oauth/callback",
    "/api/auth/accept-invite",
    "/api/auth/invite-info",
    "/api/initial-sync/start",  # Accepts deploy token OR admin session (own auth check)
    "/api/internal/schedules/reload",  # CLI schedule reload (localhost-only check in handler)
    "/api/internal/scheduler/status",  # CLI/MCP scheduler status (localhost-only check in handler)
    "/login",
    "/setup",
    "/api/health",
    "/favicon.ico",
})
# fmt: on

_PUBLIC_PREFIXES: tuple[str, ...] = (
    "/api/auth/oauth/",
    "/invite/",
    "/static/",
)

# Methods that do NOT require CSRF protection
_SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

# Localhost addresses (for is_secure_request)
_LOCALHOST_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "::1",
    }
)


class AuthMiddleware:
    """ASGI middleware that authenticates requests via session cookies or API keys."""

    def __init__(self, app: Any, project_root: Path, idle_timeout_minutes: int = 60) -> None:
        self.app = app
        self.project_root = project_root
        self._idle_timeout_minutes = idle_timeout_minutes
        # Auth toggle cache (only successful reads are cached)
        self._auth_enabled_cache: bool | None = None
        self._cache_time: float = 0.0
        # True while the most recent toggle read failed (cache hits leave it as is)
        self._toggle_read_failed: bool = False
        # Log a toggle read failure once per failure streak
        self._toggle_error_logged: bool = False
        self._toggle_unset_logged: bool = False
        # Registered local nginx domains for this project (TTL cache)
        self._local_domains_cache: frozenset[str] | None = None
        self._local_domains_time: float = 0.0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI entry point."""
        scope_type = scope.get("type")
        if scope_type == "websocket":
            await self._handle_websocket(scope, receive, send)
            return
        if scope_type != "http":
            # lifespan and any other scope type pass through unchanged
            await self.app(scope, receive, send)
            return

        # Ensure state dict exists
        if "state" not in scope:
            scope["state"] = {}
        scope["state"]["auth_disabled"] = False
        scope["state"]["session_partial"] = False

        # Check auth toggle
        if not self._is_auth_enabled():
            scope["state"]["user"] = None
            scope["state"]["auth_method"] = None
            scope["state"]["auth_disabled"] = self._is_explicitly_disabled(scope)
            await self.app(scope, receive, send)
            return

        # Check public routes
        path: str = scope.get("path", "")
        if self._is_public_route(path):
            scope["state"]["user"] = None
            scope["state"]["auth_method"] = None
            await self.app(scope, receive, send)
            return

        # Resolve auth DB path
        db_path = self._get_db_path()
        if not db_path.exists():
            logger.warning(
                "auth_db_missing",
                db_path=str(db_path),
                detail="Auth enabled but auth.db not found",
            )
            if is_running_on_cloud():
                await make_503_json()(scope, receive, send)
                return
            # Local mode: unchanged (treated as disabled, but never auth_disabled)
            scope["state"]["user"] = None
            scope["state"]["auth_method"] = None
            await self.app(scope, receive, send)
            return

        # Validate credentials (cookie takes precedence)
        headers = scope.get("headers", [])
        method: str = scope.get("method", "GET")
        user, auth_method = self._authenticate(headers, db_path)

        # Enrollment-only session (require_2fa, TOTP not set up yet): a few routes only
        enrolling = False
        if user is None:
            user = enrollment_user(db_path, _parse_cookie(headers, COOKIE_NAME))
            if user is not None:
                auth_method, enrolling = "session", True
                if not enrollment_allows(method, path):
                    if _is_browser_request(headers):
                        response = make_redirect_response(ENROLLMENT_PAGE)
                    else:
                        response = make_403_json("Two-factor enrollment is required first")
                    await response(scope, receive, send)
                    return

        # No valid credentials
        if user is None:
            if _is_browser_request(headers):
                response = make_redirect_response("/login")
            else:
                response = make_401_json()
            await response(scope, receive, send)
            return

        # CSRF check (cookie-auth only, state-changing methods)
        # Metabase proxy routes are exempt: its frontend sends POSTs without
        # Dango CSRF headers and has its own CSRF protection.  Marimo runs
        # with --no-token and its frontend also sends no Dango CSRF header, so
        # its state-changing requests must instead be same-origin (an Origin
        # header, when present, must match Host).  Dango auth is still required.
        if auth_method == "session" and method not in _SAFE_METHODS:
            if path.startswith("/notebooks/marimo/"):
                if not is_same_origin(headers):
                    logger.warning("marimo_cross_origin_refused", path=path, method=method)
                    response = make_403_json("Cross-origin request refused")
                    await response(scope, receive, send)
                    return
            elif not path.startswith("/metabase/") and not _has_csrf_header(headers):
                response = make_403_json("CSRF validation failed")
                await response(scope, receive, send)
                return

        # Set user on request state
        scope["state"]["user"] = user
        scope["state"]["auth_method"] = auth_method
        scope["state"]["session_partial"] = enrolling

        await self.app(scope, receive, send)

    async def _handle_websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Authenticate a WebSocket handshake; close with 1008 on failure.

        Order: same-origin check, auth toggle, auth.db presence, then the
        same cookie / API-key validation as HTTP.  No CSRF check (the
        Origin check covers cross-site handshakes).
        """
        headers = scope.get("headers", [])
        if not is_same_origin(headers):
            logger.warning("ws_cross_origin_refused", path=scope.get("path", ""))
            await _close_websocket(receive, send)
            return

        if "state" not in scope:
            scope["state"] = {}
        scope["state"]["auth_disabled"] = False

        if not self._is_auth_enabled():
            scope["state"]["user"] = None
            scope["state"]["auth_method"] = None
            scope["state"]["auth_disabled"] = self._is_explicitly_disabled(scope)
            await self.app(scope, receive, send)
            return

        db_path = self._get_db_path()
        if not db_path.exists():
            logger.warning(
                "auth_db_missing",
                db_path=str(db_path),
                detail="Auth enabled but auth.db not found",
            )
            if is_running_on_cloud():
                await _close_websocket(receive, send)
                return
            scope["state"]["user"] = None
            scope["state"]["auth_method"] = None
            await self.app(scope, receive, send)
            return

        user, auth_method = self._authenticate(headers, db_path)
        if user is None:
            await _close_websocket(receive, send)
            return

        scope["state"]["user"] = user
        scope["state"]["auth_method"] = auth_method
        # The open connection re-checks the credential that opened it (see routes/websocket.py)
        scope["state"]["ws_revalidate"] = lambda: self._revalidate(headers, db_path)
        await self.app(scope, receive, send)

    def _revalidate(self, headers: list[tuple[bytes, bytes]], db_path: Path) -> User | None:
        """Validate a handshake's credentials again; ``None`` once they are no longer valid.

        The same validation as the handshake, without the activity side effects: an open
        connection must neither keep an idle session alive nor count as an API key use.
        Raises (instead of answering ``None``) when the auth database cannot be read, so the
        caller can tell "revoked" from "could not check"; a missing file is not recreated.
        """
        if not db_path.exists():
            raise FileNotFoundError("auth database not found")
        user, _method = self._authenticate(headers, db_path, record_activity=False)
        return user

    def _authenticate(
        self,
        headers: list[tuple[bytes, bytes]],
        db_path: Path,
        *,
        record_activity: bool = True,
    ) -> tuple[User | None, str | None]:
        """Validate session cookie, then API key Bearer token.

        Returns ``(user, auth_method)``; ``(None, None)`` when neither is valid.
        ``record_activity=False`` leaves out the session ``last_activity`` / API key
        ``last_used_at`` updates.
        """
        cookie_token = _parse_cookie(headers, COOKIE_NAME)
        if cookie_token is not None:
            user = sessions.validate_session(
                db_path,
                cookie_token,
                idle_timeout_minutes=self._idle_timeout_minutes,
                refresh_activity=record_activity,
            )
            if user is not None:
                return user, "session"

        bearer_token = _parse_bearer_token(headers)
        if bearer_token is not None:
            user = sessions.validate_api_key(db_path, bearer_token, record_use=record_activity)
            if user is not None:
                return user, "api_key"

        return None, None

    def _is_auth_enabled(self) -> bool:
        """Check auth toggle with TTL cache; fail closed on a read error.

        A read error is never cached: the next request reads the file again.
        """
        now = time.monotonic()
        if self._auth_enabled_cache is not None and now - self._cache_time < _AUTH_TOGGLE_CACHE_TTL:
            return self._auth_enabled_cache

        try:
            enabled = is_auth_enabled(self.project_root)
            unset = not enabled and (
                signin_stays_on(self.project_root)
                or (
                    not get_auth_config_path(self.project_root).exists()
                    and self._get_db_path().exists()
                )
            )
        except Exception:
            # Unreadable toggle must never mean "auth off": closed if auth was ever set up.
            self._toggle_read_failed = True
            failing_closed = self._get_db_path().exists() or is_running_on_cloud()
            if not self._toggle_error_logged:
                logger.error(
                    "auth_toggle_read_failed", failing_closed=failing_closed, exc_info=True
                )
                self._toggle_error_logged = True
            return failing_closed

        # A cloud server never runs with auth off (``dango auth disable`` is refused there), so a
        # missing, empty or false toggle must not open middleware-only routes to anonymous callers.
        # A missing auth.db then answers 503 below instead of passing the request through.
        enabled = enabled or unset or is_running_on_cloud()
        if unset and not self._toggle_unset_logged:
            logger.warning(
                "auth_toggle_no_value",
                detail="auth.yml is missing or has no usable 'enabled' value, so sign-in stays "
                "on. Run 'dango auth enable' to record it; after that, 'dango auth disable' "
                "turns sign-in off.",
            )
        self._toggle_unset_logged = unset
        self._toggle_read_failed = False
        self._toggle_error_logged = False
        self._auth_enabled_cache = enabled
        self._cache_time = now
        return enabled

    def _is_explicitly_disabled(self, scope: Scope) -> bool:
        """True only if the toggle was read successfully as off on a local process
        and the request is a local same-origin one (see ``is_local_request``).

        Call after ``_is_auth_enabled()`` returned False.
        """
        if self._toggle_read_failed or is_running_on_cloud():
            return False
        return is_local_request(scope, self._local_domains())

    def _local_domains(self) -> frozenset[str]:
        """Local nginx domains registered for this project, cached for the toggle TTL."""
        now = time.monotonic()
        cached = self._local_domains_cache
        if cached is not None and now - self._local_domains_time < _AUTH_TOGGLE_CACHE_TTL:
            return cached
        from dango.platform.local.routing import get_registered_domains

        domains = get_registered_domains(self.project_root)
        self._local_domains_cache = domains
        self._local_domains_time = now
        return domains

    def _is_public_route(self, path: str) -> bool:
        """Check if a path is a public route that bypasses auth."""
        if path in _PUBLIC_EXACT:
            return True
        for prefix in _PUBLIC_PREFIXES:
            if path.startswith(prefix):
                return True
        return False

    def _get_db_path(self) -> Path:
        """Return path to auth.db."""
        return get_auth_db_path(self.project_root)


# ---------------------------------------------------------------------------
# Header parsing helpers (module-level for testability)
# ---------------------------------------------------------------------------


def _parse_cookie(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    """Extract a named cookie value from ASGI raw headers."""
    target = name.encode("ascii")
    for header_name, header_value in headers:
        if header_name == b"cookie":
            # Cookie header format: "name1=val1; name2=val2"
            for pair in header_value.split(b"; "):
                eq_idx = pair.find(b"=")
                if eq_idx == -1:
                    continue
                if pair[:eq_idx].strip() == target:
                    return pair[eq_idx + 1 :].strip().decode("utf-8", errors="replace")
    return None


def _parse_bearer_token(headers: list[tuple[bytes, bytes]]) -> str | None:
    """Extract Bearer token from Authorization header."""
    for header_name, header_value in headers:
        if header_name == b"authorization":
            value = header_value.decode("utf-8", errors="replace")
            if value.startswith("Bearer "):
                token = value[7:].strip()
                if token:
                    return token
    return None


async def _close_websocket(receive: Receive, send: Send) -> None:
    """Refuse a WebSocket handshake with close code 1008 (policy violation)."""
    await receive()  # consume "websocket.connect"
    await send({"type": "websocket.close", "code": 1008})


def _is_browser_request(headers: list[tuple[bytes, bytes]]) -> bool:
    """Heuristic: request is from a browser if Accept contains text/html."""
    for header_name, header_value in headers:
        if header_name == b"accept":
            return b"text/html" in header_value
    return False


def _has_csrf_header(headers: list[tuple[bytes, bytes]]) -> bool:
    """Check for CSRF protection header (X-Requested-With or X-CSRF-Protection)."""
    return any(name in (b"x-requested-with", b"x-csrf-protection") for name, _value in headers)


#: Public name for routes that do their own cookie authentication (public routes).
has_csrf_header = _has_csrf_header


# ---------------------------------------------------------------------------
# Utility for downstream tasks (TASK-016 cookie settings)
# ---------------------------------------------------------------------------


def is_secure_request(scope: Mapping[str, Any]) -> bool:
    """Detect if request should use Secure cookies.

    Returns ``True`` if the connection is HTTPS or if the host is not
    localhost / 127.0.0.1 (i.e. likely behind a reverse proxy with TLS).
    """
    # HTTPS scheme
    if scope.get("scheme") == "https":
        return True
    # Check host — non-localhost implies production / proxy
    server: tuple[str, int] | None = scope.get("server")
    if server is not None:
        host = server[0]
        if host not in _LOCALHOST_HOSTS:
            return True
    return False
