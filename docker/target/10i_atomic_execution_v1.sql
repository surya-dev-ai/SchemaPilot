-- SchemaPilot Phase 10I: atomic restricted DDL + success ledger orchestration.
-- Provision only on an explicitly approved target. This script installs routines;
-- it does not call the execution function or execute a migration.
BEGIN;

DO $phase10i_roles$
DECLARE
    owner_oid oid;
    executor_oid oid;
    login_oid oid;
BEGIN
    IF current_setting('server_version_num')::integer < 160000
       OR current_setting('server_version_num')::integer >= 170000 THEN
        RAISE EXCEPTION 'Phase 10I requires PostgreSQL 16';
    END IF;
    SELECT oid INTO owner_oid FROM pg_catalog.pg_roles WHERE rolname='schemapilot_execution_owner';
    SELECT oid INTO executor_oid FROM pg_catalog.pg_roles WHERE rolname='schemapilot_execution_executor';
    IF owner_oid IS NULL OR executor_oid IS NULL THEN
        RAISE EXCEPTION 'Phase 10H execution roles are missing';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE oid=owner_oid
               AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                    OR rolreplication OR rolbypassrls)) THEN
        RAISE EXCEPTION 'incompatible execution owner role';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE oid=executor_oid
               AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                    OR rolreplication OR rolbypassrls)) THEN
        RAISE EXCEPTION 'incompatible execution executor role';
    END IF;
    SELECT oid INTO login_oid FROM pg_catalog.pg_roles
     WHERE rolname='schemapilot_target_execution';
    IF login_oid IS NULL THEN
        CREATE ROLE schemapilot_target_execution LOGIN INHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
        SELECT oid INTO login_oid FROM pg_catalog.pg_roles
         WHERE rolname='schemapilot_target_execution';
    ELSIF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE oid=login_oid
                  AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
                       OR rolbypassrls OR NOT rolcanlogin)) THEN
        RAISE EXCEPTION 'incompatible execution login role';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members
               WHERE member=login_oid AND roleid=owner_oid) THEN
        RAISE EXCEPTION 'execution login must not be a member of execution owner';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members
               WHERE member=login_oid AND roleid<>executor_oid) THEN
        RAISE EXCEPTION 'execution login has unexpected memberships';
    END IF;
END
$phase10i_roles$;

GRANT schemapilot_execution_executor TO schemapilot_target_execution;

CREATE TABLE IF NOT EXISTS schemapilot_execution.atomic_execution_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    version integer NOT NULL,
    function_body_md5 text NOT NULL CHECK (function_body_md5 ~ '^[0-9a-f]{32}$')
);
ALTER TABLE schemapilot_execution.atomic_execution_version
    OWNER TO schemapilot_execution_owner;

SET LOCAL ROLE schemapilot_execution_owner;

CREATE OR REPLACE FUNCTION schemapilot_execution.execution_schema_fingerprint()
RETURNS text
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fingerprint$
    SELECT 'sha256:' || pg_catalog.encode(
        pg_catalog.sha256(pg_catalog.convert_to(
            pg_catalog.jsonb_build_object(
                'relations', coalesce((
                    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                        'name', c.relname,
                        'kind', c.relkind,
                        'columns', (SELECT coalesce(pg_catalog.jsonb_agg(
                            pg_catalog.jsonb_build_object(
                                'name', a.attname,
                                'type', pg_catalog.format_type(a.atttypid, a.atttypmod),
                                'not_null', a.attnotnull,
                                'default', pg_catalog.pg_get_expr(d.adbin, d.adrelid)
                            ) ORDER BY a.attnum), '[]'::jsonb)
                            FROM pg_catalog.pg_attribute a
                            LEFT JOIN pg_catalog.pg_attrdef d
                              ON d.adrelid=a.attrelid AND d.adnum=a.attnum
                            WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped),
                        'constraints', (SELECT coalesce(pg_catalog.jsonb_agg(
                            pg_catalog.pg_get_constraintdef(con.oid, true) ORDER BY con.conname),
                            '[]'::jsonb)
                            FROM pg_catalog.pg_constraint con WHERE con.conrelid=c.oid),
                        'indexes', (SELECT coalesce(pg_catalog.jsonb_agg(
                            pg_catalog.pg_get_indexdef(i.indexrelid) ORDER BY ix.relname),
                            '[]'::jsonb)
                            FROM pg_catalog.pg_index i
                            JOIN pg_catalog.pg_class ix ON ix.oid=i.indexrelid
                            WHERE i.indrelid=c.oid)
                    ) ORDER BY c.relname)
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='bookstore' AND c.relkind IN ('r','p')
                ), '[]'::jsonb),
                'sequences', coalesce((
                    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                        'name', c.relname, 'type', pg_catalog.format_type(s.seqtypid, NULL),
                        'start', s.seqstart, 'increment', s.seqincrement,
                        'min', s.seqmin, 'max', s.seqmax, 'cycle', s.seqcycle
                    ) ORDER BY c.relname)
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                    JOIN pg_catalog.pg_sequence s ON s.seqrelid=c.oid
                    WHERE n.nspname='bookstore' AND c.relkind='S'
                ), '[]'::jsonb)
            )::text, 'UTF8'
        )), 'hex')
$fingerprint$;

CREATE OR REPLACE FUNCTION schemapilot_execution.execute_approved_migration(
    p_operations pg_catalog.jsonb,
    p_binding pg_catalog.jsonb
)
RETURNS TABLE(changed_count integer, ledger_id bigint, resulting_schema_fingerprint text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '5s'
SET statement_timeout = '60s'
AS $orchestrator$
DECLARE
    target_ref text;
    workflow text;
    migration text;
    baseline text;
    payload_keys text[];
    current_fp text;
    after_fp text;
BEGIN
    IF p_binding IS NULL OR pg_catalog.jsonb_typeof(p_binding) IS DISTINCT FROM 'object'
       OR p_binding - ARRAY[
          'target_reference','workflow_id','migration_id','artifact_checksum',
          'report_checksum','evidence_fingerprint','approval_decision_id',
          'approver_identity','backup_id','backup_checksum',
          'baseline_schema_fingerprint','execution_identity','postgres_version'
       ]::text[] <> '{}'::jsonb
       OR NOT (p_binding ?& ARRAY[
          'target_reference','workflow_id','migration_id','artifact_checksum',
          'report_checksum','evidence_fingerprint','approval_decision_id',
          'approver_identity','backup_id','backup_checksum',
          'baseline_schema_fingerprint','execution_identity','postgres_version'
       ]::text[]) THEN
        RAISE EXCEPTION 'execution binding has an invalid shape' USING ERRCODE='22023';
    END IF;
    target_ref := p_binding->>'target_reference';
    workflow := p_binding->>'workflow_id';
    migration := p_binding->>'migration_id';
    baseline := p_binding->>'baseline_schema_fingerprint';
    IF target_ref !~ '^target_[a-z0-9_-]{16,120}$'
       OR workflow='' OR migration !~ '^[a-zA-Z0-9_-]{1,128}$'
       OR (p_binding->>'artifact_checksum') !~ '^sha256:[0-9a-f]{64}$'
       OR (p_binding->>'report_checksum') !~ '^sha256:[0-9a-f]{64}$'
       OR (p_binding->>'evidence_fingerprint') !~ '^sha256:[0-9a-f]{64}$'
       OR (p_binding->>'backup_checksum') !~ '^sha256:[0-9a-f]{64}$'
       OR baseline !~ '^sha256:[0-9a-f]{64}$'
       OR (p_binding->>'approval_decision_id')=''
       OR (p_binding->>'approver_identity')=''
       OR (p_binding->>'backup_id')=''
       OR (p_binding->>'execution_identity')=''
       OR (p_binding->>'postgres_version') !~ '^16\.' THEN
        RAISE EXCEPTION 'execution binding failed validation' USING ERRCODE='22023';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(target_ref || ':' || workflow || ':' || migration, 0)
    );
    IF EXISTS (SELECT 1 FROM schemapilot_execution.execution_ledger l
               WHERE l.target_reference=target_ref AND l.migration_id=migration) THEN
        RAISE EXCEPTION 'migration already has a successful execution record'
            USING ERRCODE='23505';
    END IF;
    current_fp := schemapilot_execution.execution_schema_fingerprint();
    IF current_fp IS DISTINCT FROM baseline THEN
        RAISE EXCEPTION 'execution baseline fingerprint changed' USING ERRCODE='40001';
    END IF;
    changed_count := schemapilot_execution.execute_migration_operations(p_operations);
    after_fp := schemapilot_execution.execution_schema_fingerprint();
    INSERT INTO schemapilot_execution.execution_ledger(
        target_reference, workflow_id, migration_id, artifact_checksum, report_checksum,
        evidence_fingerprint, approval_decision_id, approver_identity, backup_id,
        backup_checksum, baseline_schema_fingerprint, resulting_schema_fingerprint,
        execution_identity, postgres_version, outcome
    ) VALUES (
        target_ref, workflow, migration, p_binding->>'artifact_checksum',
        p_binding->>'report_checksum', p_binding->>'evidence_fingerprint',
        p_binding->>'approval_decision_id', p_binding->>'approver_identity',
        p_binding->>'backup_id', p_binding->>'backup_checksum', baseline, after_fp,
        p_binding->>'execution_identity', p_binding->>'postgres_version', 'succeeded'
    ) RETURNING schemapilot_execution.execution_ledger.ledger_id INTO ledger_id;
    resulting_schema_fingerprint := after_fp;
    RETURN NEXT;
END
$orchestrator$;

RESET ROLE;

DO $phase10i_version$
DECLARE body text;
        rows integer;
BEGIN
    SELECT p.prosrc INTO body FROM pg_catalog.pg_proc p
     WHERE p.oid='schemapilot_execution.execute_approved_migration(jsonb,jsonb)'::regprocedure;
    SELECT count(*) INTO rows FROM schemapilot_execution.atomic_execution_version;
    IF rows=0 THEN
        INSERT INTO schemapilot_execution.atomic_execution_version(singleton, version, function_body_md5)
        VALUES (true, 1, md5(body));
    ELSIF rows<>1 OR (SELECT version FROM schemapilot_execution.atomic_execution_version
                      WHERE singleton)<>1
          OR (SELECT function_body_md5 FROM schemapilot_execution.atomic_execution_version
              WHERE singleton)<>md5(body) THEN
        RAISE EXCEPTION 'incompatible Phase 10I orchestration version';
    END IF;
END
$phase10i_version$;

REVOKE ALL ON FUNCTION schemapilot_execution.execute_migration_operations(pg_catalog.jsonb)
    FROM schemapilot_execution_executor;
REVOKE ALL ON FUNCTION schemapilot_execution.execute_approved_migration(
    pg_catalog.jsonb, pg_catalog.jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION schemapilot_execution.execution_schema_fingerprint() FROM PUBLIC;
REVOKE ALL ON TABLE schemapilot_execution.atomic_execution_version FROM PUBLIC;
GRANT USAGE ON SCHEMA schemapilot_execution TO schemapilot_execution_executor;
GRANT EXECUTE ON FUNCTION schemapilot_execution.execute_approved_migration(
    pg_catalog.jsonb, pg_catalog.jsonb) TO schemapilot_execution_executor;
GRANT EXECUTE ON FUNCTION schemapilot_execution.execution_schema_fingerprint()
    TO schemapilot_execution_executor;
COMMIT;
