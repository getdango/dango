"""dango/auth/invites.py

Look up the user a pending invite token belongs to (the token is valid and not expired).

Used by the invite page (old `/invite/<token>` links) and by `POST /api/auth/invite-info` (links
that carry the token after `#`). Level 1 module; local code, runs on Windows, macOS and Linux.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from dango.auth.database import get_user_by_invite_token_hash
from dango.auth.models import User
from dango.auth.security import hash_token

INVALID_INVITE = "This invite link is invalid or has expired."


def pending_invite_user(db_path: Path, token: str) -> User | None:
    """The user whose invite *token* is valid and not yet expired, else None."""
    user = get_user_by_invite_token_hash(db_path, hash_token(token))
    if user is None or user.invite_expires_at is None:
        return None
    if user.invite_expires_at <= datetime.now(timezone.utc):
        return None
    return user
