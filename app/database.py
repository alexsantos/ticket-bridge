"""
database.py
-----------
Management of the asynchronous PostgreSQL connection pool (via psycopg3 +
pool).

We deliberately keep database interaction as explicit SQL (no heavy ORM):
the table count is small, the concurrency logic (FOR UPDATE SKIP LOCKED)
needs fine-grained control, and an ORM would add complexity without real
benefit in this context.
"""
import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

import psycopg
from psycopg_pool import AsyncConnectionPool
from psycopg.rows import dict_row
from psycopg.types.json import JsonbBinaryDumper, JsonbDumper

from app.config import get_settings

logger = logging.getLogger(__name__)

_pool: AsyncConnectionPool | None = None

# psycopg3 doesn't adapt plain dicts to jsonb by default (unlike psycopg2) -
# every jsonb column in this schema (systems.auth_config, conversations.metadata,
# outbox.payload, audit_log.detail) is written from a plain Python dict
# throughout the codebase, so register this once globally instead of
# wrapping every call site in Jsonb(...).
psycopg.adapters.register_dumper(dict, JsonbDumper)
psycopg.adapters.register_dumper(dict, JsonbBinaryDumper)


async def init_pool() -> None:
    """Initializes the connection pool. Called at application startup (lifespan)."""
    global _pool
    settings = get_settings()
    _pool = AsyncConnectionPool(
        conninfo=settings.database_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        kwargs={"row_factory": dict_row, "autocommit": False},
        # Test each connection as it's taken from the pool, so one the
        # server dropped (a Cloud SQL failover or maintenance restart, a
        # proxy restart) is replaced instead of failing the request that
        # got it. One round trip per checkout - nothing at this traffic.
        check=AsyncConnectionPool.check_connection,
        open=False,
    )
    await _pool.open(wait=True, timeout=15)
    logger.info("Database connection pool initialized.")


async def close_pool() -> None:
    """Closes the connection pool. Called at application shutdown (lifespan)."""
    global _pool
    if _pool is not None:
        await _pool.close()
        logger.info("Database connection pool closed.")


async def ping(timeout: float = 3.0) -> None:
    """
    Raises unless the database answers `SELECT 1` within `timeout` seconds.
    Used by GET /ready (app/main.py), so a load balancer stops sending
    traffic to an instance that can't reach the database.
    """
    if _pool is None:
        raise RuntimeError("Connection pool not initialized - init_pool() was not called.")

    async def _select_one() -> None:
        async with _pool.connection(timeout=timeout) as conn:
            await conn.execute("SELECT 1")

    await asyncio.wait_for(_select_one(), timeout)


@asynccontextmanager
async def get_connection() -> AsyncIterator:
    """
    Context manager to obtain a connection from the pool within an
    endpoint/service.

    Typical usage:
        async with get_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT ...")
    """
    if _pool is None:
        raise RuntimeError("Connection pool not initialized - init_pool() was not called.")
    async with _pool.connection() as conn:
        yield conn
