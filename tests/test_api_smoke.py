"""
test_api_smoke.py
------------------
The app starts against a real, migrated database and serves both the API
and the static frontend.

    pytest tests/test_api_smoke.py -v
"""


async def test_health(client):
    resp = await client.get("/health")
    assert resp.json() == {"status": "ok"}


async def test_ready_when_the_database_answers(client):
    resp = await client.get("/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "ok"}


async def test_not_ready_when_the_database_doesnt(client, monkeypatch):
    from app import database

    async def unreachable(timeout=3.0):
        raise TimeoutError("simulated")

    monkeypatch.setattr(database, "ping", unreachable)
    resp = await client.get("/ready")
    assert resp.status_code == 503
    assert resp.json() == {"status": "unavailable", "database": "unreachable"}
    # Liveness is unaffected - the process itself is fine.
    assert (await client.get("/health")).status_code == 200


async def test_frontend_is_served_and_always_revalidated(client):
    resp = await client.get("/")
    assert resp.status_code == 200
    assert "Ticket Bridge" in resp.text
    assert resp.headers["cache-control"] == "no-cache"


async def test_seeded_admin_can_log_in(admin):
    resp = await admin.get("/api/v1/auth/me")
    assert resp.json() == {"username": "admin", "must_change_password": False}


async def test_recovers_from_connections_the_server_dropped(client, app_env):
    """What a Cloud SQL failover or proxy restart does to pooled connections."""
    import psycopg

    assert (await client.get("/ready")).status_code == 200  # the pool now holds an open connection
    with psycopg.connect(app_env, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
    resp = await client.get("/ready")
    assert resp.status_code == 200
    assert (await client.get("/api/v1/topics")).status_code in (200, 401)
