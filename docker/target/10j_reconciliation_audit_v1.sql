-- SchemaPilot Phase 10H reconciliation audit table
-- Run against the dedicated target database.
BEGIN;

-- Ensure the role for audit ownership exists.
DO $roles$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'schemapilot_audit_owner') THEN
        CREATE ROLE schemapilot_audit_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
END
$roles$;

CREATE SCHEMA IF NOT EXISTS schemapilot_audit AUTHORIZATION schemapilot_audit_owner;

-- Create audit table for reconciliation events.
CREATE TABLE IF NOT EXISTS schemapilot_audit.reconciliation_audit (
    event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    target_reference TEXT NOT NULL,
    migration_id TEXT NOT NULL,
    execution_identity TEXT,
    actor_identity TEXT NOT NULL,
    event_timestamp TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    result_status TEXT NOT NULL CHECK (result_status IN ('reconciled_committed','reconciled_not_committed','manual_intervention')),
    reason_code TEXT NOT NULL
);

-- Append‑only protection: reject any UPDATE or DELETE.
CREATE OR REPLACE FUNCTION schemapilot_audit.reject_audit_mutation()
RETURNS trigger
LANGUAGE plpgsql AS $function$
BEGIN
    RAISE EXCEPTION 'reconciliation audit is append‑only' USING ERRCODE = '55000';
END;
$function$;

CREATE TRIGGER audit_mutation_protect_before_update
BEFORE UPDATE OR DELETE ON schemapilot_audit.reconciliation_audit
FOR EACH ROW EXECUTE FUNCTION schemapilot_audit.reject_audit_mutation();

COMMIT;
