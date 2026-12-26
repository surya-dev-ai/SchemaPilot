-- SchemaPilot Phase 10G target infrastructure, ledger version 1.
-- Run manually against a dedicated target only after reviewing this file.
-- This script creates no execution function and executes no migration SQL.
BEGIN;

DO $roles$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'schemapilot_execution_owner') THEN
        CREATE ROLE schemapilot_execution_owner NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'schemapilot_execution_owner'
          AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'incompatible schemapilot_execution_owner role';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'schemapilot_execution_writer') THEN
        CREATE ROLE schemapilot_execution_writer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS;
    ELSIF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'schemapilot_execution_writer'
          AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'incompatible schemapilot_execution_writer role';
    END IF;
END
$roles$;

CREATE SCHEMA IF NOT EXISTS schemapilot_execution AUTHORIZATION schemapilot_execution_owner;
DO $schema_owner$
BEGIN
    IF (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'schemapilot_execution')
       <> 'schemapilot_execution_owner' THEN
        RAISE EXCEPTION 'incompatible schemapilot_execution schema owner';
    END IF;
END
$schema_owner$;

SET LOCAL ROLE schemapilot_execution_owner;

CREATE TABLE IF NOT EXISTS schemapilot_execution.ledger_schema_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    version integer NOT NULL,
    installed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

DO $version$
DECLARE
    existing_version integer;
    version_rows integer;
    actual_columns text[];
BEGIN
    SELECT array_agg(column_name::text ORDER BY ordinal_position)
      INTO actual_columns
      FROM information_schema.columns
     WHERE table_schema = 'schemapilot_execution' AND table_name = 'ledger_schema_version';
    IF actual_columns IS DISTINCT FROM ARRAY['singleton', 'version', 'installed_at']::text[] THEN
        RAISE EXCEPTION 'incompatible execution ledger version table shape';
    END IF;
    IF (SELECT pg_get_userbyid(relowner) FROM pg_class
         WHERE oid = 'schemapilot_execution.ledger_schema_version'::regclass)
       <> 'schemapilot_execution_owner' THEN
        RAISE EXCEPTION 'incompatible execution ledger version table owner';
    END IF;
    SELECT count(*), min(version) INTO version_rows, existing_version
      FROM schemapilot_execution.ledger_schema_version;
    IF version_rows = 0 THEN
        INSERT INTO schemapilot_execution.ledger_schema_version(singleton, version) VALUES (true, 1);
    ELSIF version_rows <> 1 OR existing_version <> 1 THEN
        RAISE EXCEPTION 'incompatible execution ledger schema version';
    END IF;
END
$version$;

DO $function_shape$
DECLARE
    function_oid oid;
    function_body text;
    function_owner text;
BEGIN
    SELECT p.oid, p.prosrc, pg_get_userbyid(p.proowner)
      INTO function_oid, function_body, function_owner
      FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'schemapilot_execution'
       AND p.proname = 'reject_ledger_mutation'
       AND pg_get_function_identity_arguments(p.oid) = '';
    IF function_oid IS NOT NULL AND (
        function_owner <> 'schemapilot_execution_owner'
        OR regexp_replace(function_body, '^[[:space:]]+|[[:space:]]+$', '', 'g') <> $$BEGIN
    RAISE EXCEPTION 'execution ledger is append-only' USING ERRCODE = '55000';
END$$
    ) THEN
        RAISE EXCEPTION 'incompatible execution ledger protection function';
    END IF;
END
$function_shape$;

DO $ledger_shape$
DECLARE
    actual_columns text[];
    actual_types text[];
    expected_columns constant text[] := ARRAY[
        'ledger_id', 'target_reference', 'workflow_id', 'migration_id',
        'artifact_checksum', 'report_checksum', 'evidence_fingerprint',
        'approval_decision_id', 'approver_identity', 'backup_id', 'backup_checksum',
        'baseline_schema_fingerprint', 'resulting_schema_fingerprint',
        'execution_identity', 'postgres_version', 'executed_at', 'outcome'
    ];
    expected_types constant text[] := ARRAY[
        'bigint', 'text', 'text', 'text', 'text', 'text', 'text', 'text', 'text', 'text',
        'text', 'text', 'text', 'text', 'text', 'timestamp with time zone', 'text'
    ];
    unique_constraints integer;
BEGIN
    IF to_regclass('schemapilot_execution.execution_ledger') IS NOT NULL THEN
        SELECT array_agg(column_name::text ORDER BY ordinal_position)
          INTO actual_columns
          FROM information_schema.columns
         WHERE table_schema = 'schemapilot_execution' AND table_name = 'execution_ledger';
        IF actual_columns IS DISTINCT FROM expected_columns THEN
            RAISE EXCEPTION 'incompatible execution ledger table shape';
        END IF;
        SELECT array_agg(format_type(a.atttypid, a.atttypmod) ORDER BY a.attnum)
          INTO actual_types
          FROM pg_attribute a
         WHERE a.attrelid = 'schemapilot_execution.execution_ledger'::regclass
           AND a.attnum > 0 AND NOT a.attisdropped;
        IF actual_types IS DISTINCT FROM expected_types THEN
            RAISE EXCEPTION 'incompatible execution ledger column types';
        END IF;
        SELECT count(*) INTO unique_constraints FROM pg_constraint
         WHERE conrelid = 'schemapilot_execution.execution_ledger'::regclass
           AND contype = 'u'
           AND conname IN (
               'uq_execution_ledger_target_workflow_migration',
               'uq_execution_ledger_target_migration'
           );
        IF unique_constraints <> 2 OR NOT EXISTS (
            SELECT 1 FROM pg_constraint
             WHERE conrelid = 'schemapilot_execution.execution_ledger'::regclass
               AND contype = 'p'
        ) THEN
            RAISE EXCEPTION 'incompatible execution ledger constraints';
        END IF;
        IF (SELECT attidentity FROM pg_attribute
             WHERE attrelid = 'schemapilot_execution.execution_ledger'::regclass
               AND attname = 'ledger_id') <> 'a' THEN
            RAISE EXCEPTION 'incompatible execution ledger identity key';
        END IF;
        IF (SELECT pg_get_userbyid(relowner) FROM pg_class
             WHERE oid = 'schemapilot_execution.execution_ledger'::regclass)
           <> 'schemapilot_execution_owner' THEN
            RAISE EXCEPTION 'incompatible execution ledger owner';
        END IF;
    END IF;
END
$ledger_shape$;

CREATE TABLE IF NOT EXISTS schemapilot_execution.execution_ledger (
    ledger_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_reference text NOT NULL CHECK (length(target_reference) BETWEEN 16 AND 128),
    workflow_id text NOT NULL CHECK (length(workflow_id) BETWEEN 1 AND 128),
    migration_id text NOT NULL CHECK (length(migration_id) BETWEEN 1 AND 128),
    artifact_checksum text NOT NULL CHECK (artifact_checksum ~ '^sha256:[0-9a-f]{64}$'),
    report_checksum text NOT NULL CHECK (report_checksum ~ '^sha256:[0-9a-f]{64}$'),
    evidence_fingerprint text NOT NULL CHECK (evidence_fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    approval_decision_id text NOT NULL CHECK (length(approval_decision_id) BETWEEN 1 AND 128),
    approver_identity text NOT NULL CHECK (length(approver_identity) BETWEEN 1 AND 320),
    backup_id text NOT NULL CHECK (length(backup_id) BETWEEN 1 AND 128),
    backup_checksum text NOT NULL CHECK (backup_checksum ~ '^sha256:[0-9a-f]{64}$'),
    baseline_schema_fingerprint text NOT NULL CHECK (baseline_schema_fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    resulting_schema_fingerprint text NOT NULL CHECK (resulting_schema_fingerprint ~ '^sha256:[0-9a-f]{64}$'),
    execution_identity text NOT NULL CHECK (length(execution_identity) BETWEEN 1 AND 320),
    postgres_version text NOT NULL CHECK (length(postgres_version) BETWEEN 1 AND 64),
    executed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    outcome text NOT NULL CHECK (outcome = 'succeeded'),
    CONSTRAINT uq_execution_ledger_target_workflow_migration
        UNIQUE (target_reference, workflow_id, migration_id),
    CONSTRAINT uq_execution_ledger_target_migration
        UNIQUE (target_reference, migration_id)
);

CREATE OR REPLACE FUNCTION schemapilot_execution.reject_ledger_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    RAISE EXCEPTION 'execution ledger is append-only' USING ERRCODE = '55000';
END
$function$;

DO $trigger_check$
DECLARE
    expected_function oid := 'schemapilot_execution.reject_ledger_mutation()'::regprocedure;
    existing_function oid;
    enabled char;
    trigger_type smallint;
BEGIN
    SELECT tgfoid, tgenabled, tgtype INTO existing_function, enabled, trigger_type FROM pg_trigger
     WHERE tgrelid = 'schemapilot_execution.execution_ledger'::regclass
       AND tgname = 'execution_ledger_append_only' AND NOT tgisinternal;
    IF existing_function IS NULL THEN
        CREATE TRIGGER execution_ledger_append_only
          BEFORE UPDATE OR DELETE OR TRUNCATE
          ON schemapilot_execution.execution_ledger
          FOR EACH STATEMENT
          EXECUTE FUNCTION schemapilot_execution.reject_ledger_mutation();
    ELSIF existing_function <> expected_function OR enabled <> 'O' OR trigger_type <> 58 THEN
        RAISE EXCEPTION 'incompatible execution ledger append-only trigger';
    END IF;
END
$trigger_check$;

RESET ROLE;
REVOKE ALL ON SCHEMA schemapilot_execution FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA schemapilot_execution FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA schemapilot_execution FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA schemapilot_execution FROM PUBLIC;
GRANT USAGE ON SCHEMA schemapilot_execution TO schemapilot_execution_writer;
GRANT SELECT, INSERT ON schemapilot_execution.execution_ledger TO schemapilot_execution_writer;
GRANT USAGE, SELECT ON SEQUENCE schemapilot_execution.execution_ledger_ledger_id_seq
    TO schemapilot_execution_writer;
GRANT SELECT ON schemapilot_execution.ledger_schema_version TO schemapilot_execution_writer;
GRANT EXECUTE ON FUNCTION schemapilot_execution.reject_ledger_mutation() TO schemapilot_execution_owner;
COMMIT;
