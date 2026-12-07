"""dango/auth/password_reset.py

Password reset or change as one database transaction: the new password hash, the end of every session
of the user and the revoking of every API key of the user are saved together or not at all.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from dango.auth.database import _connect, get_user_by_id
from dango.auth.models import User
from dango.exceptions import UserNotFoundError


def reset_user_password(
    db_path: Path, user_id: str, password_hash: str, *, must_change_password: bool = True
) -> User:
    """Set ``password_hash``, end the user's sessions and revoke the user's API keys, all in one
    transaction.

    ``must_change_password`` is True for an admin reset (the user must pick a new password at the
    next sign-in) and False when users change their own password.

    If any step fails nothing is changed: the old password, sessions and API keys stay as they were.

    Raises:
        UserNotFoundError: If the user does not exist (nothing is changed).
    """
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect(db_path)
    try:
        # Take the write lock first, so the three updates see one state of the database
        conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = conn.execute(
                "UPDATE users SET password_hash = ?, must_change_password = ?, "
                "password_changed_at = ?, updated_at = ? WHERE id = ?",
                (password_hash, int(must_change_password), now, now, user_id),
            )
            if cursor.rowcount == 0:
                raise UserNotFoundError(f"User '{user_id}' not found", context={"user_id": user_id})
            conn.execute(
                "UPDATE sessions SET is_active = 0 WHERE user_id = ? AND is_active = 1",
                (user_id,),
            )
            conn.execute(
                "UPDATE api_keys SET is_active = 0 WHERE user_id = ? AND is_active = 1",
                (user_id,),
            )
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    finally:
        conn.close()

    user = get_user_by_id(db_path, user_id)
    if user is None:  # deleted between the commit and this read
        raise UserNotFoundError(f"User '{user_id}' not found", context={"user_id": user_id})
    return user
