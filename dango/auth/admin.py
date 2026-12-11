"""dango/auth/admin.py

Business logic for admin management and auth configuration.

Provides helpers for reading/writing the auth toggle in ``.dango/auth.yml``,
creating the first admin user on startup, and formatting credential output
for the terminal.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.panel import Panel

from dango.auth.database import create_user, list_users
from dango.auth.models import Role, User
from dango.auth.security import generate_temp_password, hash_password
from dango.config.loader import ConfigLoader
from dango.exceptions import UserExistsError

# Default admin address for ``dango init --skip-wizard`` when DANGO_ADMIN_EMAIL is unset.
# Metabase rejects addresses whose domain has no dot (e.g. ``admin@localhost``).
SKIP_WIZARD_DEFAULT_ADMIN_EMAIL = "admin@dango.test"

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def get_auth_db_path(project_root: Path) -> Path:
    """Return path to ``.dango/auth.db``."""
    return project_root / ".dango" / "auth.db"


def get_auth_config_path(project_root: Path) -> Path:
    """Return path to ``.dango/auth.yml``."""
    return project_root / ".dango" / "auth.yml"


# ---------------------------------------------------------------------------
# Auth toggle (reads/writes .dango/auth.yml)
# ---------------------------------------------------------------------------


def is_auth_enabled(project_root: Path) -> bool:
    """Read enabled flag from ``.dango/auth.yml``.

    Returns ``False`` if the file is missing or has no ``enabled`` key.
    """
    config_path = get_auth_config_path(project_root)
    if not config_path.exists():
        return False
    loader = ConfigLoader(project_root)
    data: dict[str, Any] = loader.load_yaml(config_path)
    return bool(data.get("enabled", False))


def is_auth_explicitly_disabled(project_root: Path) -> bool:
    """True only if ``.dango/auth.yml`` was read successfully and says ``enabled: false``.

    Stricter than ``not is_auth_enabled()``: only an explicit boolean false (or ``0``) counts.
    A missing file, an empty file, a file without an ``enabled`` key, a null, string, list or
    mapping value, and a file that cannot be read or parsed all return ``False``.
    """
    config_path = get_auth_config_path(project_root)
    try:
        if not config_path.is_file():
            return False
        data = ConfigLoader(project_root).load_yaml(config_path)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    value = data.get("enabled")
    return isinstance(value, int) and not value  # bool is a subclass of int


def signin_stays_on(project_root: Path) -> bool:
    """True if ``auth.yml`` exists without turning sign-in off and sign-in has been set up.

    Callers combine it as ``is_auth_enabled(root) or signin_stays_on(root)``, so a file without a
    usable ``enabled`` value keeps sign-in on once ``auth.db`` exists. A missing file is not
    covered here: the web app writes ``enabled: true`` for it at startup, and the auth
    middleware keeps sign-in on if it disappears later.
    """
    return (
        get_auth_config_path(project_root).is_file()
        and get_auth_db_path(project_root).exists()
        and not is_auth_explicitly_disabled(project_root)
    )


def signin_off_without_a_choice(project_root: Path) -> bool:
    """True if ``auth.yml`` exists without a usable ``enabled`` value and sign-in was never set up.

    The file cannot be read or parsed, or its ``enabled`` value is missing or false-like without
    being an explicit ``false``, and there is no ``auth.db``. The web server then runs with
    sign-in off, as for ``enabled: false`` (``AuthMiddleware._is_auth_enabled``, local process),
    although nobody chose that. A cloud server is not covered (sign-in is never off there).
    """
    if not get_auth_config_path(project_root).is_file():
        return False
    if get_auth_db_path(project_root).exists() or is_auth_explicitly_disabled(project_root):
        return False
    try:
        return not is_auth_enabled(project_root)
    except Exception:  # noqa: BLE001 - unreadable toggle without auth.db: sign-in is off
        return True


def set_auth_enabled(project_root: Path, *, enabled: bool) -> None:
    """Write enabled flag to ``.dango/auth.yml``.

    Preserves any other keys already present in the file.
    """
    config_path = get_auth_config_path(project_root)
    loader = ConfigLoader(project_root)

    with loader.config_lock():  # read and save with no other command's change in between
        data: dict[str, Any] = {}
        if config_path.exists():
            data = loader.load_yaml(config_path)

        data["enabled"] = enabled
        loader.save_yaml(data, config_path)


# ---------------------------------------------------------------------------
# Admin bootstrapping
# ---------------------------------------------------------------------------


def ensure_admin(
    db_path: Path,
    email: str,
    password: str | None = None,
) -> tuple[User, str] | None:
    """Create an admin user if none exists.

    ``password`` is used as given (and not flagged for change) when supplied; otherwise a
    temporary password is generated and the user must change it at first login.

    Returns ``(user, raw_password)`` if a new admin was created, or
    ``None`` if an admin already exists.
    """
    users = list_users(db_path, active_only=True)
    admins = [u for u in users if u.role == Role.ADMIN]
    if admins:
        return None

    raw_password = password if password is not None else generate_temp_password()
    user = User(
        email=email,
        password_hash=hash_password(raw_password),
        role=Role.ADMIN,
        must_change_password=password is None,
        password_changed_at=datetime.now(timezone.utc),
    )
    try:
        create_user(db_path, user)
    except UserExistsError:
        # Another worker already created admin (multi-worker race)
        return None
    return user, raw_password


# ---------------------------------------------------------------------------
# Credential display
# ---------------------------------------------------------------------------


def format_credentials_panel(
    email: str,
    password: str,
    *,
    title: str = "Admin account created",
) -> Panel:
    """Return a Rich ``Panel`` displaying credentials.

    The panel is formatted for terminal output with clear instructions
    to save the temporary password.
    """
    content = (
        f"[bold]Email:[/bold]    {email}\n"
        f"[bold]Password:[/bold] {password}\n"
        "\n"
        "[dim]Save this password — it will not be shown again.[/dim]\n"
        "[dim]The user must change it on first login.[/dim]"
    )
    return Panel(content, title=f"[green]{title}[/green]", border_style="green")
