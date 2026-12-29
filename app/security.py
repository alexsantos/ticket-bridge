"""
security.py
-----------
Authentication of inbound calls:

  1. POST /api/v1/events, and GET/POST /api/v1/inbox for a pull system -
     authenticated with a per-system API key (api_keys table), sent in
     the `X-API-Key` header.
  2. POST /api/v1/sync (manual sync trigger) - an admin session (as in 3),
     or, only if SCHEDULER_SHARED_SECRET is configured, that secret in the
     `X-Scheduler-Secret` header, for a caller that can't log in (Cloud
     Scheduler on Cloud Run - see `authorize_sync` below). This has
     nothing to do with the in-process scheduler (app/scheduler.py), which
     calls the same sync logic directly in-process and needs no
     authentication.
  3. Configuration/audit endpoints (/api/v1/systems, /api/v1/topics,
     /api/v1/conversations, /api/v1/audit, /api/v1/deliveries,
     /api/v1/users) - authenticated with a human
     admin session: an httpOnly cookie validated against the `sessions`
     table (`require_login` below). See app/api/auth.py. This used to be
     left to an external authentication proxy (Cloud Run IAM / IAP) - see
     CLAUDE.md Decision 11 for why that's no longer assumed.

We never store API keys, session tokens, or passwords in plaintext - API
keys and session tokens only as a SHA-256 hash, passwords only as a
bcrypt hash. Outbound secrets (sent *by* the bridge, so they can't be
hashed) are stored encrypted - see app/services/secret_store.py.
"""
import hashlib
import hmac
import secrets

import bcrypt
from fastapi import Cookie, Header, HTTPException, status

from app.config import get_settings
from app.database import get_connection


def hash_key(raw_key: str) -> str:
    """Computes the SHA-256 hash of a plaintext key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str]:
    """
    Generates a new inbound API key: (plaintext, sha256_hash). Only the
    hash is meant to be persisted (api_keys.key_hash) - the plaintext is
    returned to the caller once, at creation time, and is never stored or
    retrievable again.
    """
    raw_key = secrets.token_urlsafe(32)
    return raw_key, hash_key(raw_key)


async def authenticate_system(x_api_key: str = Header(..., alias="X-API-Key")) -> str:
    """
    FastAPI dependency: validates the API key sent by an external system
    and returns the authenticated system's code (to use as `source` in the
    recorded events).
    """
    key_hash = hash_key(x_api_key)
    async with get_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT k.system_code, s.active, s.archived_at FROM api_keys k
                JOIN systems s ON s.code = k.system_code
                WHERE k.key_hash = %(hash)s AND k.active = TRUE
                """,
                {"hash": key_hash},
            )
            row = await cur.fetchone()

    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key.",
        )
    if row["archived_at"] is not None:
        # The key is valid; the system is retired (CLAUDE.md Decision 19).
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"System '{row['system_code']}' is archived. Ask an admin to unarchive it.",
        )
    if not row["active"]:
        # Switched off means both directions (CLAUDE.md Decision 23).
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"System '{row['system_code']}' is inactive. Ask an admin to switch it on.",
        )
    return row["system_code"]


async def authorize_sync(
    x_scheduler_secret: str | None = Header(default=None, alias="X-Scheduler-Secret"),
    session_token: str | None = Cookie(default=None, alias=get_settings().session_cookie_name),
) -> None:
    """
    FastAPI dependency for POST /api/v1/sync: an admin session, or - only if
    SCHEDULER_SHARED_SECRET is configured - that secret in
    X-Scheduler-Secret (for an external scheduler that can't log in, e.g.
    Cloud Scheduler on Cloud Run). With no secret configured the header is
    never accepted, so an unset secret can't be matched by an empty or
    default value. See CLAUDE.md Decision 14.
    """
    secret = get_settings().scheduler_shared_secret
    if x_scheduler_secret is not None:
        if secret and hmac.compare_digest(x_scheduler_secret, secret):
            return
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid scheduler secret.")
    await require_login(session_token)


def hash_password(raw_password: str) -> str:
    """Computes a bcrypt hash of a plaintext password, for storage in users.password_hash."""
    return bcrypt.hashpw(raw_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(raw_password: str, password_hash: str) -> bool:
    """Checks a plaintext password against a stored bcrypt hash."""
    return bcrypt.checkpw(raw_password.encode("utf-8"), password_hash.encode("utf-8"))


# Hash of a discarded random password, at hash_password's own cost. Login
# checks against it when the username doesn't exist, so that takes as long
# as a wrong password and doesn't reveal which usernames are real.
UNKNOWN_USER_HASH = "$2b$12$Qjyk83E/XApdKKblqrBmV.EFCxMQjTqsHDQ6rzUMZT2tfuDTAx5la"


def generate_session_token() -> tuple[str, str]:
    """
    Generates a new admin session token: (plaintext, sha256_hash) - mirrors
    generate_api_key(). The plaintext is only ever held by the browser (as
    the httpOnly session cookie's value, set once at login in
    app/api/auth.py); only the hash is persisted (sessions.token_hash).
    """
    raw_token = secrets.token_urlsafe(32)
    return raw_token, hash_key(raw_token)


def generate_temporary_password() -> str:
    """
    A one-time password for a new user or a password reset (CLAUDE.md
    Decision 21): shown to the admin once, stored only as a bcrypt hash,
    and replaced by the user at their next sign-in (must_change_password).
    """
    return secrets.token_urlsafe(12)


async def require_session(
    session_token: str | None = Cookie(default=None, alias=get_settings().session_cookie_name)
) -> dict:
    """
    FastAPI dependency: validates the admin session cookie and returns
    {username, must_change_password}, or raises 401. Only GET /auth/me and
    POST /auth/change-password use this directly - they're what a user who
    still has a temporary password needs. Everything else uses
    require_login, which also refuses such a user.
    """
    if session_token is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated.")

    token_hash = hash_key(session_token)
    async with get_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT u.username, u.must_change_password FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = %(hash)s AND s.active = TRUE
                  AND s.expires_at > now() AND u.active = TRUE
                """,
                {"hash": token_hash},
            )
            row = await cur.fetchone()

    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired or invalid.")
    return dict(row)


async def require_login(
    session_token: str | None = Cookie(default=None, alias=get_settings().session_cookie_name)
) -> str:
    """
    FastAPI dependency: validates the admin session cookie and returns the
    authenticated username, or raises 401. Applied at the router level
    (dependencies=[Depends(require_login)] on each APIRouter(...)) to
    systems.py/topics.py/conversations.py/audit.py/deliveries.py/users.py,
    and called by authorize_sync.

    A user who still has a temporary password gets 403 until they set
    their own (CLAUDE.md Decision 21) - 403, not 401, because the frontend
    treats every 401 as "session expired, go to login".
    """
    session = await require_session(session_token)
    if session["must_change_password"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Set a new password first.")
    return session["username"]
