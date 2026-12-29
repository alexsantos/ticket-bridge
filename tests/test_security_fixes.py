"""
test_security_fixes.py
----------------------
Regression tests for CLAUDE.md Decision 23: one misconfigured system can't
hold up the others, a conversation_id alone isn't permission to post, an
inactive system's key is refused, and login doesn't reveal which usernames
exist or store unbounded input.

    pytest tests/test_security_fixes.py -v
"""
import asyncio

import httpx
import pytest

from app.api import auth
from app.security import UNKNOWN_USER_HASH, hash_password
from app.services.dispatcher import DeliveryError, deliver
from tests.helpers import ADMIN_PASSWORD, SYSTEM_A_KEY, SYSTEM_B_KEY, query, send_event

LOGIN = "/api/v1/auth/login"
SYSTEM_B = "/api/v1/systems/system_b"


# --- deliveries -------------------------------------------------------------

@pytest.mark.parametrize("url, secret", [
    ("http://127.0.0.1:99999/hook", None),
    ("http://127.0.0.1:1/hook", "sécret-value"),
    ("http://127.0.0.1:1/hook", "secret\nvalue"),
])
async def test_an_undeliverable_configuration_is_a_delivery_error_without_the_secret(url, secret):
    with pytest.raises(DeliveryError) as exc_info:
        await deliver(base_url=url, auth_config={}, payload={}, resolved_secret=secret)
    for leaked in ("cret", "xe9", "value"):
        assert leaked not in str(exc_info.value).replace("system's secret", "").replace("URL and secret", "")


async def test_a_broken_system_does_not_hold_up_or_repeat_other_deliveries(admin, app_env, monkeypatch):
    received = []

    class MockClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            def handler(request):
                if request.url.host == "broken.example":
                    raise RuntimeError("not an httpx error")
                received.append(str(request.url))
                return httpx.Response(200)
            super().__init__(*args, **{**kwargs, "transport": httpx.MockTransport(handler)})

    created = await admin.post("/api/v1/systems", json={
        "code": "broken", "name": "Broken", "base_url": "https://broken.example/hook", "topics": ["INFRA"],
    })
    assert created.status_code == 201, created.text
    for ref, to in (("A-1", "system_b"), ("A-2", "broken")):
        await send_event(admin, SYSTEM_A_KEY, external_ref=ref, status="new", topic_code="INFRA", recipients=[to])

    monkeypatch.setattr("app.services.dispatcher.httpx.AsyncClient", MockClient)
    for _ in range(2):
        assert (await admin.post("/api/v1/sync")).status_code == 200

    assert len(received) == 1
    rows = await query(app_env, "SELECT destination, status, attempts FROM outbox ORDER BY id")
    assert [(r["destination"], r["status"], r["attempts"]) for r in rows] == [
        ("system_b", "sent", 0), ("broken", "pending", 2),
    ]


@pytest.mark.parametrize("change", [
    {"base_url": "http://host:99999/"},
    {"base_url": "http://host:0/"},
    {"base_url": "http://[bad/"},
    {"base_url": "ftp://host/"},
    {"base_url": "host/hook"},
    {"base_url": "https://ho st/"},
    {"base_url": ""},
    {"outbound_secret": "sécret"},
    {"outbound_secret": "a\nb"},
    {"outbound_secret": "trailing "},
    {"auth_config": {"header": "X Key"}},
    {"auth_config": {"header": None}},
    {"auth_config": {"value_prefix": "é "}},
])
async def test_settings_that_could_never_be_delivered_are_refused(admin, change):
    assert (await admin.patch(SYSTEM_B, json=change)).status_code == 422


@pytest.mark.parametrize("change", [
    {"base_url": "http://simulator-a:8090/webhook"},
    {"base_url": "https://[::1]:8443/hook?x=1"},
    {"outbound_secret": "a b/+=~"},
    {"auth_config": {"header": "Authorization", "value_prefix": "Bearer "}},
    {"auth_config": {"value_prefix": ""}},
])
async def test_ordinary_settings_are_still_accepted(admin, change):
    resp = await admin.patch(SYSTEM_B, json=change)
    assert resp.status_code == 200, resp.text


# --- who may post -----------------------------------------------------------

async def _conversation(client) -> str:
    resp = await send_event(client, SYSTEM_A_KEY, external_ref="A-1", status="new", topic_code="PATIENT_ADMIN")
    return resp.json()["conversation_id"]


async def test_an_unrelated_system_cannot_post_to_a_conversation(admin, app_env):
    conversation_id = await _conversation(admin)
    await admin.post("/api/v1/systems", json={"code": "other", "name": "Other", "delivery_mode": "pull"})
    key = (await admin.post("/api/v1/systems/other/api-keys", json={})).json()["api_key"]

    resp = await send_event(admin, key, external_ref="O-1", status="closed", conversation_id=conversation_id)

    assert resp.status_code == 403
    assert (await query(app_env, "SELECT overall_status FROM conversations"))[0]["overall_status"] == "new"
    assert (await query(app_env, "SELECT count(*) AS n FROM outbox"))[0]["n"] == 1


async def test_a_participant_that_unsubscribed_can_still_close_its_ticket(admin):
    conversation_id = await _conversation(admin)
    await admin.patch("/api/v1/systems/system_a", json={"topics": []})
    resp = await send_event(admin, SYSTEM_A_KEY, external_ref="A-1", status="closed", conversation_id=conversation_id)
    assert resp.status_code == 200, resp.text


async def test_an_inactive_system_can_neither_send_nor_collect(admin):
    await admin.patch(SYSTEM_B, json={"active": False, "delivery_mode": "pull"})
    sent = await send_event(admin, SYSTEM_B_KEY, external_ref="B-1", status="new", topic_code="INFRA")
    inbox = await admin.get("/api/v1/inbox", headers={"X-API-Key": SYSTEM_B_KEY})
    assert (sent.status_code, inbox.status_code) == (403, 403)
    assert "inactive" in sent.json()["detail"]

    await admin.patch(SYSTEM_B, json={"active": True})
    assert (await admin.get("/api/v1/inbox", headers={"X-API-Key": SYSTEM_B_KEY})).status_code == 200


# --- login ------------------------------------------------------------------

async def test_oversized_login_input_is_refused_and_not_stored(client, app_env):
    for body in (
        {"username": "x" * 129, "password": "x"},
        {"username": "admin", "password": "é" * 37},   # 74 bytes
        {"username": "nobody", "password": "é" * 37},
    ):
        assert (await client.post(LOGIN, json=body)).status_code == 422
    assert (await query(app_env, "SELECT count(*) AS n FROM audit_log"))[0]["n"] == 0


async def test_a_new_password_over_72_bytes_is_refused(admin):
    resp = await admin.post("/api/v1/auth/change-password",
                            json={"current_password": ADMIN_PASSWORD, "new_password": "é" * 37})
    assert resp.status_code == 422


async def test_unknown_users_cost_the_same_bcrypt_check(client, monkeypatch):
    checked = []
    monkeypatch.setattr(auth, "verify_password", lambda raw, hashed: checked.append(hashed) or True)
    resp = await client.post(LOGIN, json={"username": "nobody", "password": "x"})
    assert resp.status_code == 401  # even if the dummy hash were to match
    assert checked == [UNKNOWN_USER_HASH]
    assert UNKNOWN_USER_HASH[:7] == hash_password("x")[:7]  # same algorithm and cost


async def test_parallel_guesses_cannot_run_past_the_lockout(client, monkeypatch):
    monkeypatch.setattr(auth, "_login_slots", asyncio.Semaphore(2))  # bound to this test's event loop
    codes = [r.status_code for r in await asyncio.gather(
        *(client.post(LOGIN, json={"username": "admin", "password": "wrong"}) for _ in range(12))
    )]
    assert set(codes) == {401, 429}
    assert codes.count(401) <= 6  # 5 allowed, plus at most one already in flight
