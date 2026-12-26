-- SchemaPilot Phase 10K: OPT-IN bookstore ownership transfer for restricted execution.
-- Version 1.
--
-- **********************************************************************
-- OPT-IN ONLY — DISPOSABLE / PHASE 10I TEST DATABASES
-- **********************************************************************
-- This script transfers ownership of the bookstore schema and its relations
-- to schemapilot_execution_owner so Phase 10H's SECURITY DEFINER executor
-- can alter eligible bookstore tables (owner must equal current_user /
-- schemapilot_execution_owner).
--
-- Hard rules:
--   * NEVER apply this script to the persistent schemapilot_target database.
--   * NEVER apply this script to schemapilot-target-db / port 5436 or any
--     long-lived target volume.
--   * ONLY run on disposable Phase 10I / test databases whose name starts
--     with schemapilot_phase10i (enforced below). Equivalent disposable
--     names that do not match that prefix will be refused.
--   * This file lives under docker/target/ and is NOT under init/; it is
--     never auto-applied by target container bootstrap.
--
-- Prerequisites: Phase 10G ledger roles (or an equivalent compatible
-- schemapilot_execution_owner role). This script creates the owner role if
-- missing, matching the 10G pattern; it does not install 10H/10I functions.
-- **********************************************************************

BEGIN;

DO $phase10k_guard$
BEGIN
    IF current_database() = 'schemapilot_target' THEN
        RAISE EXCEPTION
            'refusing Phase 10K ownership transfer on persistent schemapilot_target';
    END IF;
    IF current_database() !~ '^schemapilot_phase10i' THEN
        RAISE EXCEPTION
            'refusing Phase 10K ownership transfer: database % is not a disposable Phase 10I database (name must start with schemapilot_phase10i)',
            current_database();
    END IF;
    IF current_setting('server_version_num')::integer < 160000
       OR current_setting('server_version_num')::integer >= 170000 THEN
        RAISE EXCEPTION 'Phase 10K ownership transfer requires PostgreSQL 16';
    END IF;
END
$phase10k_guard$;

-- Ensure schemapilot_execution_owner exists (same shape as 10G). Prefer applying
-- 10g_execution_ledger_v1.sql first; this block is idempotent and fail-closed.
DO $phase10k_roles$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'schemapilot_execution_owner'
    ) THEN
        CREATE ROLE schemapilot_execution_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
         WHERE rolname = 'schemapilot_execution_owner'
           AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'incompatible schemapilot_execution_owner role';
    END IF;
END
$phase10k_roles$;

DO $phase10k_bookstore$
DECLARE
    owner_oid oid;
    schema_oid oid;
    rel record;
BEGIN
    SELECT oid INTO owner_oid
      FROM pg_catalog.pg_roles
     WHERE rolname = 'schemapilot_execution_owner';
    IF owner_oid IS NULL THEN
        RAISE EXCEPTION 'schemapilot_execution_owner role is missing';
    END IF;

    SELECT oid INTO schema_oid
      FROM pg_catalog.pg_namespace
     WHERE nspname = 'bookstore';
    IF schema_oid IS NULL THEN
        RAISE EXCEPTION 'bookstore schema is missing; create it before ownership transfer';
    END IF;

    -- Least-surprise transfer matching what Phase 10H requires: schema plus
    -- tables/partitions and sequences (IDENTITY-backed) under bookstore.
    EXECUTE 'ALTER SCHEMA bookstore OWNER TO schemapilot_execution_owner';

    FOR rel IN
        SELECT c.oid, c.relname, c.relkind
          FROM pg_catalog.pg_class c
         WHERE c.relnamespace = schema_oid
           AND c.relkind IN ('r', 'p', 'S')
         ORDER BY CASE c.relkind WHEN 'S' THEN 1 ELSE 0 END, c.relname
    LOOP
        IF rel.relkind IN ('r', 'p') THEN
            EXECUTE format(
                'ALTER TABLE bookstore.%I OWNER TO schemapilot_execution_owner',
                rel.relname
            );
        ELSIF rel.relkind = 'S' THEN
            EXECUTE format(
                'ALTER SEQUENCE bookstore.%I OWNER TO schemapilot_execution_owner',
                rel.relname
            );
        END IF;
    END LOOP;

    IF (SELECT nspowner FROM pg_catalog.pg_namespace WHERE oid = schema_oid)
       IS DISTINCT FROM owner_oid THEN
        RAISE EXCEPTION 'bookstore schema ownership transfer failed';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM pg_catalog.pg_class c
         WHERE c.relnamespace = schema_oid
           AND c.relkind IN ('r', 'p', 'S')
           AND c.relowner IS DISTINCT FROM owner_oid
    ) THEN
        RAISE EXCEPTION 'bookstore relation ownership transfer incomplete';
    END IF;
END
$phase10k_bookstore$;

COMMIT;
