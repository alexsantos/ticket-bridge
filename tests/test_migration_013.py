"""
test_migration_013.py
----------------------
migrations/013_user_management.sql against a real database: the seeded
admin is made to replace its password only while it still has the known
default from 005, never once it was changed.

    pytest tests/test_migration_013.py -v
"""
from pathlib import Path

import psycopg
import pytest

from app.security import hash_password
from tests.helpers import query

MIGRATION = Path(__file__).parent.parent / "migrations" / "013_user_management.sql"


def _rerun_from_pre_013(database_url: str) -> None:
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("ALTER TABLE users DROP COLUMN must_change_password")
        conn.execute(MIGRATION.read_text())


async def test_flags_the_admin_that_still_has_the_default_password(app_env):
    _rerun_from_pre_013(app_env)
    [row] = await query(app_env, "SELECT must_change_password FROM users WHERE username = 'admin'")
    assert row["must_change_password"] is True


@pytest.mark.parametrize("username", ["admin", "maria"])
async def test_leaves_changed_or_other_users_alone(app_env, username):
    if username == "admin":
        await query(app_env, "UPDATE users SET password_hash = %(h)s", {"h": hash_password("changed-already")})
    else:
        # Same default hash, but not the seeded account.
        await query(app_env, "UPDATE users SET username = 'maria'")
    _rerun_from_pre_013(app_env)
    [row] = await query(app_env, "SELECT must_change_password FROM users")
    assert row["must_change_password"] is False
