-- One-time DB setup for LiteLLM on the EXISTING Postgres instance.
-- Prisma creates all tables (LiteLLM_SpendLogs, keys, teams, ...) on first boot.
--
-- OPTION A — what THIS deployment uses: reuse existing database "llm_gateway",
-- LiteLLM tables live in their own schema "litellm".
-- Reason: llm_gateway_user has no CREATE on schema "public" (Postgres 15+ default),
-- but does have database-level CREATE, so it can own its own schema.
-- Run as the app user (no superuser needed):
--   psql "postgresql://llm_gateway_user:<password>@localhost:5432/llm_gateway" -c \
--     "CREATE SCHEMA IF NOT EXISTS litellm AUTHORIZATION llm_gateway_user;"
-- Then DATABASE_URL in .env MUST carry ?schema=litellm (already set).

CREATE SCHEMA IF NOT EXISTS litellm AUTHORIZATION llm_gateway_user;

-- OPTION B — cleaner if you have superuser access: dedicated database + user.
-- Run as postgres superuser, then drop ?schema=litellm from DATABASE_URL:
--   CREATE USER litellm_user WITH PASSWORD 'CHANGE_ME';
--   CREATE DATABASE litellm OWNER litellm_user;
