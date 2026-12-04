"""
users.py
--------
Admin user management for the frontend's Setup › Users (CLAUDE.md
Decision 21): list users, add one, reset a password, deactivate and
reactivate. Every user is a full admin - there are no roles.

New users and password resets get a temporary password generated here
and returned once (same one-time reveal as inbound API keys, Decision
10); the user must replace it at their next sign-in (`must_change_password`,
enforced by require_login in app/security.py). Users are never deleted -
deactivating keeps them for the audit trail, as api_keys does.

Two guards keep the panel reachable: nobody can deactivate or reset
themselves here (Account › Change password is for that), and the last
active user can't be deactivated.
"""
from fastapi import APIRouter, Depends, HTTPException, status

from app.database import get_connection
from app.schemas import TemporaryPasswordOut, UserAdminOut, UserCreate
from app.security import generate_temporary_password, hash_password, require_login
from app.services.audit_service import record_audit

router = APIRouter(prefix="/api/v1/users", tags=["users"], dependencies=[Depends(require_login)])


async def _get_user_id(cur, username: str) -> int:
    await cur.execute("SELECT id FROM users WHERE username = %(u)s FOR UPDATE", {"u": username})
    row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No user named '{username}'.")
    return row["id"]


async def _revoke_sessions(cur, user_id: int) -> None:
    await cur.execute(
        "UPDATE sessions SET active = FALSE, revoked_at = now() WHERE user_id = %(id)s AND active = TRUE",
        {"id": user_id},
    )


def _refuse_self(username: str, actor: str, action: str) -> None:
    if username == actor:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"You can't {action} yourself.")


@router.get("", response_model=list[UserAdminOut])
async def list_users() -> list[UserAdminOut]:
    async with get_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT u.username, u.active, u.must_change_password, u.created_at,
                       (SELECT max(s.created_at) FROM sessions s WHERE s.user_id = u.id) AS last_login_at
                FROM users u
                ORDER BY u.username
                """
            )
            rows = await cur.fetchall()
    return [UserAdminOut(**row) for row in rows]


@router.post("", response_model=TemporaryPasswordOut, status_code=status.HTTP_201_CREATED)
async def create_user(payload: UserCreate, actor: str = Depends(require_login)) -> TemporaryPasswordOut:
    temporary_password = generate_temporary_password()
    async with get_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                # Case-insensitive, so 'Maria' can't sit next to 'maria' (users
                # created by hand before this endpoint may have capitals).
                await cur.execute(
                    "SELECT 1 FROM users WHERE lower(username) = lower(%(u)s)", {"u": payload.username}
                )
                if await cur.fetchone():
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT, detail="A user with that name already exists."
                    )
                await cur.execute(
                    """
                    INSERT INTO users (username, password_hash, must_change_password)
                    VALUES (%(u)s, %(h)s, TRUE)
                    """,
                    {"u": payload.username, "h": hash_password(temporary_password)},
                )
            await record_audit(
                conn, event_type="admin_user_created", detail={"username": payload.username, "by": actor}
            )
    return TemporaryPasswordOut(username=payload.username, temporary_password=temporary_password)


@router.post("/{username}/reset-password", response_model=TemporaryPasswordOut)
async def reset_password(username: str, actor: str = Depends(require_login)) -> TemporaryPasswordOut:
    """
    Replaces the password with a new temporary one, signs the user out
    everywhere, and lifts a login lockout (see _recent_failed_logins in
    app/api/auth.py).
    """
    _refuse_self(username, actor, "reset the password of")
    temporary_password = generate_temporary_password()
    async with get_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                user_id = await _get_user_id(cur, username)
                await cur.execute(
                    "UPDATE users SET password_hash = %(h)s, must_change_password = TRUE WHERE id = %(id)s",
                    {"h": hash_password(temporary_password), "id": user_id},
                )
                await _revoke_sessions(cur, user_id)
            await record_audit(
                conn, event_type="admin_password_reset", detail={"username": username, "by": actor}
            )
    return TemporaryPasswordOut(username=username, temporary_password=temporary_password)


@router.post("/{username}/deactivate", status_code=status.HTTP_204_NO_CONTENT)
async def deactivate_user(username: str, actor: str = Depends(require_login)) -> None:
    """Refuses sign-in from now on and ends the user's open sessions."""
    _refuse_self(username, actor, "deactivate")
    async with get_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                # Lock every active user first, so two admins deactivating each
                # other at the same moment can't leave nobody able to sign in.
                await cur.execute("SELECT username FROM users WHERE active = TRUE FOR UPDATE")
                active = {row["username"] for row in await cur.fetchall()}
                user_id = await _get_user_id(cur, username)
                if username in active and len(active) == 1:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="This is the last active user - deactivating it would lock everyone out.",
                    )
                await cur.execute("UPDATE users SET active = FALSE WHERE id = %(id)s", {"id": user_id})
                await _revoke_sessions(cur, user_id)
            await record_audit(
                conn, event_type="admin_user_deactivated", detail={"username": username, "by": actor}
            )


@router.post("/{username}/reactivate", status_code=status.HTTP_204_NO_CONTENT)
async def reactivate_user(username: str, actor: str = Depends(require_login)) -> None:
    """Allows sign-in again, with the password the user had. Reset it as well if that's not wanted."""
    async with get_connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                user_id = await _get_user_id(cur, username)
                await cur.execute("UPDATE users SET active = TRUE WHERE id = %(id)s", {"id": user_id})
            await record_audit(
                conn, event_type="admin_user_reactivated", detail={"username": username, "by": actor}
            )
