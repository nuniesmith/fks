-- =============================================================================
-- 033_webui_api_tokens_admin_cap.sql — allow 'admin' as an API-token role cap
-- =============================================================================
-- fks 027 created webui_api_tokens with role_cap CHECK (operator, viewer):
-- "no admin tokens", so everything admin-only needed a human session
-- (EDGE_FACTORY_PLAN §6.3, "no PAT arms money"). The operator reversed that
-- decision on 2026-12-02: administering the platform from a phone is
-- impractical, so a personal access token may now be capped at 'admin'.
--
-- The guards that remain live in fks-web's AuthService, not here:
--   * only an admin can mint an admin token (a cap above the minter's own
--     role is refused), and
--   * a token's effective role stays min(owner's CURRENT role, role_cap),
--     so demoting or disabling the owner demotes the token with it.
--
-- 027's CREATE block is deliberately left exactly as applied; this file
-- supersedes its CHECK. fks-web's schema.sql / schema.ts carry the widened
-- CHECK for fresh single-role installs.
--
-- Idempotent — safe to re-run and safe to apply BY HAND to the live database
-- (fks-migrate applies it on deploy).
--
-- Prerequisites:
--   * 027_webui_api_tokens.sql — creates webui_api_tokens.
-- =============================================================================

\getenv fks_db RUBY_DB

\connect :fks_db

ALTER TABLE webui_api_tokens
    DROP CONSTRAINT IF EXISTS webui_api_tokens_role_cap_check;

ALTER TABLE webui_api_tokens
    ADD CONSTRAINT webui_api_tokens_role_cap_check
    CHECK (role_cap IN ('admin','operator','viewer'));
