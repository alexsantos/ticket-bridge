"""
test_api_users.py
------------------
Admin user management (CLAUDE.md Decision 21) against a real database:
temporary passwords and the forced change that follows, the guards that
keep someone able to sign in, sessions ending on reset/deactivate, the
lockout lifted by a reset, and the audit trail of who did what.

    pytest tests/test_api_users.py -v
"""
import httpx
import pytest
from fastapi import HTTPException

from app.config import get_settings
from tests.helpers import ADMIN_PASSWORD, query

USERS = "/api/v1/users"
LOGIN = "/api/v1/auth/login"


@pytest.fixture
async def other_client(app_env):
    """A second, independent browser."""
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _create(admin, username="maria") -> str:
    resp = await admin.post(USERS, json={"username": username})
    assert resp.status_code == 201, resp.text
    assert resp.json()["username"] == username
    return resp.json()["temporary_password"]


async def _sign_in_and_set_password(client, username, temporary, new="a-new-password"):
    assert (await client.post(LOGIN, json={"username": username, "password": temporary})).status_code == 200
    resp = await client.post(
        "/api/v1/auth/change-password", json={"current_password": temporary, "new_password": new}
    )
    assert resp.status_code == 204, resp.text


async def test_list_users_shows_the_seeded_admin(admin):
    resp = await admin.get(USERS)
    assert resp.status_code == 200
    [user] = resp.json()
    assert user["username"] == "admin" and user["active"] is True
    assert user["must_change_password"] is False and user["last_login_at"] is not None


async def test_users_need_a_session(client):
    assert (await client.get(USERS)).status_code == 401
    assert (await client.post(USERS, json={"username": "maria"})).status_code == 401


async def test_new_user_must_set_a_password_before_anything_else(admin, other_client, app_env):
    temporary = await _create(admin)
    assert len(temporary) >= 16

    login = await other_client.post(LOGIN, json={"username": "maria", "password": temporary})
    assert login.status_code == 200 and login.json()["must_change_password"] is True

    # Everything but /me and change-password is closed - with 403, never 401.
    me = await other_client.get("/api/v1/auth/me")
    assert me.json() == {"username": "maria", "must_change_password": True}
    for path in ("/api/v1/systems", USERS, "/api/v1/audit"):
        resp = await other_client.get(path)
        assert resp.status_code == 403 and resp.json()["detail"] == "Set a new password first."
    assert (await other_client.post("/api/v1/sync")).status_code == 403

    # The temporary password can't simply be kept.
    same = await other_client.post(
        "/api/v1/auth/change-password", json={"current_password": temporary, "new_password": temporary}
    )
    assert same.status_code == 400

    resp = await other_client.post(
        "/api/v1/auth/change-password", json={"current_password": temporary, "new_password": "marias-own-pw"}
    )
    assert resp.status_code == 204
    assert (await other_client.get("/api/v1/systems")).status_code == 200
    assert (await other_client.get("/api/v1/auth/me")).json()["must_change_password"] is False

    [row] = await query(app_env, "SELECT detail FROM audit_log WHERE event_type = 'admin_user_created'")
    assert row["detail"] == {"username": "maria", "by": "admin"}


@pytest.mark.parametrize("username", ["maria", "Maria", "MARIA"])
async def test_duplicate_names_are_refused_whatever_the_case(admin, app_env, username):
    await _create(admin)
    if username != "maria":
        # Users created by hand before this API may have capitals.
        await query(app_env, "UPDATE users SET username = %(u)s WHERE username = 'maria'", {"u": username})
    resp = await admin.post(USERS, json={"username": "maria"})
    assert resp.status_code == 409


@pytest.mark.parametrize("username", ["ab", "Maria", "-maria", "maria silva", "x" * 65])
async def test_invalid_usernames_are_refused(admin, username):
    assert (await admin.post(USERS, json={"username": username})).status_code == 422


async def test_reset_password_signs_the_user_out_and_forces_a_change(admin, other_client, app_env):
    await _sign_in_and_set_password(other_client, "maria", await _create(admin))
    assert (await other_client.get("/api/v1/systems")).status_code == 200

    resp = await admin.post(f"{USERS}/maria/reset-password")
    assert resp.status_code == 200
    temporary = resp.json()["temporary_password"]

    assert (await other_client.get("/api/v1/systems")).status_code == 401  # session ended
    old = await other_client.post(LOGIN, json={"username": "maria", "password": "a-new-password"})
    assert old.status_code == 401
    login = await other_client.post(LOGIN, json={"username": "maria", "password": temporary})
    assert login.json()["must_change_password"] is True

    [row] = await query(app_env, "SELECT detail FROM audit_log WHERE event_type = 'admin_password_reset'")
    assert row["detail"] == {"username": "maria", "by": "admin"}


async def test_reset_password_lifts_a_lockout(admin, other_client, monkeypatch):
    monkeypatch.setattr(get_settings(), "login_max_failed_attempts", 2)
    await _create(admin)
    for _ in range(2):
        await other_client.post(LOGIN, json={"username": "maria", "password": "wrong-guess"})
    temporary = (await admin.post(f"{USERS}/maria/reset-password")).json()["temporary_password"]
    resp = await other_client.post(LOGIN, json={"username": "maria", "password": temporary})
    assert resp.status_code == 200


async def test_deactivate_ends_sessions_and_refuses_sign_in(admin, other_client, app_env):
    await _sign_in_and_set_password(other_client, "maria", await _create(admin))

    assert (await admin.post(f"{USERS}/maria/deactivate")).status_code == 204
    assert (await other_client.get("/api/v1/systems")).status_code == 401
    login = await other_client.post(LOGIN, json={"username": "maria", "password": "a-new-password"})
    assert login.status_code == 401
    users = {u["username"]: u for u in (await admin.get(USERS)).json()}
    assert users["maria"]["active"] is False

    assert (await admin.post(f"{USERS}/maria/reactivate")).status_code == 204
    login = await other_client.post(LOGIN, json={"username": "maria", "password": "a-new-password"})
    assert login.status_code == 200

    events = await query(
        app_env,
        "SELECT event_type, detail FROM audit_log WHERE event_type LIKE 'admin_user_%%activated' ORDER BY id",
    )
    assert [(e["event_type"], e["detail"]["by"]) for e in events] == [
        ("admin_user_deactivated", "admin"),
        ("admin_user_reactivated", "admin"),
    ]


async def test_nobody_can_reset_or_deactivate_themselves(admin):
    assert (await admin.post(f"{USERS}/admin/deactivate")).status_code == 400
    assert (await admin.post(f"{USERS}/admin/reset-password")).status_code == 400


async def test_last_active_user_guard_when_target_is_the_only_one(admin, app_env):
    # Self-deactivation is refused, so normally two users are active when
    # this runs. The guard is for a race: two admins deactivating each other
    # at once. Simulated here as the second request, after the first won.
    await _create(admin)
    await query(app_env, "UPDATE users SET active = FALSE WHERE username = 'admin'")
    await query(app_env, "UPDATE users SET active = TRUE, must_change_password = FALSE WHERE username = 'maria'")
    from app.api.users import deactivate_user

    with pytest.raises(HTTPException) as exc:
        await deactivate_user("maria", actor="admin")
    assert exc.value.status_code == 409


async def test_unknown_user_is_404(admin):
    assert (await admin.post(f"{USERS}/nobody/deactivate")).status_code == 404
    assert (await admin.post(f"{USERS}/nobody/reactivate")).status_code == 404
    assert (await admin.post(f"{USERS}/nobody/reset-password")).status_code == 404


async def test_seeded_admin_with_default_password_must_change_it(client, app_env):
    await query(app_env, "UPDATE users SET must_change_password = TRUE WHERE username = 'admin'")
    login = await client.post(LOGIN, json={"username": "admin", "password": ADMIN_PASSWORD})
    assert login.json()["must_change_password"] is True
    assert (await client.get("/api/v1/systems")).status_code == 403
