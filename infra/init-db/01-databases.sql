-- Runs once, on first initialisation of an empty Postgres data volume.
-- Executed by the postgres entrypoint against POSTGRES_DB as the superuser.
--
-- Two responsibilities:
--   1. enable pgvector on the application database
--   2. create a separate database for Langfuse
--
-- Application tables are NOT created here. They are owned by Alembic
-- (see ARCHITECTURE.md section 5) -- no manual DDL.

-- 1. pgvector on the application database.
--    Used for Tutor retrieval over concept_sources and for misconception
--    deduplication. The Alembic baseline also guards this, so a database
--    created outside compose still works.
CREATE EXTENSION IF NOT EXISTS vector;

-- 2. Langfuse gets its own database in the same instance. Langfuse manages
--    this schema with its own migrations; nothing in this repo reads it.
--    Cannot run inside a transaction block, hence a bare statement.
CREATE DATABASE langfuse;
