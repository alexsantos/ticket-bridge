-- =============================================================================
-- 013_user_management.sql
--
-- Admin user management from the frontend (CLAUDE.md Decision 21). Users
-- are added and have their passwords reset with a temporary password the
-- bridge generates and shows once; `must_change_password` makes the user
-- choose their own at the next sign-in - until then every admin endpoint
-- answers 403 (app/security.py, require_login).
--
-- The seeded `admin` (005_admin_authentication.sql) is flagged too, but
-- only while it still has the known default password from that migration:
-- a deployment that already changed it is untouched.
--
-- Run with: psql "$DATABASE_URL" -f migrations/013_user_management.sql
-- =============================================================================

BEGIN;

ALTER TABLE users ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE users SET must_change_password = TRUE
WHERE username = 'admin'
  AND password_hash = '$2b$12$7vnVFaM7IeXK/QS2angmN.6TX7IMGuyc4zG9se4.b9HS8ygp1e0VG';

COMMIT;
