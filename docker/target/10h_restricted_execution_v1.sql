-- SchemaPilot Phase 10H restricted target execution function, version 1.
-- Provision manually only after explicit target approval. This script installs a
-- typed SECURITY DEFINER function; it does not call the function or run a migration.
BEGIN;

DO $phase10h_roles$
DECLARE
    owner_oid oid;
    writer_oid oid;
    executor_oid oid;
BEGIN
    IF current_setting('server_version_num')::integer < 160000
       OR current_setting('server_version_num')::integer >= 170000 THEN
        RAISE EXCEPTION 'Phase 10H requires PostgreSQL 16';
    END IF;

    SELECT oid INTO owner_oid FROM pg_catalog.pg_roles
     WHERE rolname = 'schemapilot_execution_owner';
    SELECT oid INTO writer_oid FROM pg_catalog.pg_roles
     WHERE rolname = 'schemapilot_execution_writer';
    IF owner_oid IS NULL OR writer_oid IS NULL THEN
        RAISE EXCEPTION 'Phase 10G execution ledger roles are missing';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
         WHERE oid = owner_oid
           AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'incompatible execution owner role';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
         WHERE oid = writer_oid
           AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                OR rolreplication OR rolbypassrls)
    ) THEN
        RAISE EXCEPTION 'incompatible execution writer role';
    END IF;

    SELECT oid INTO executor_oid FROM pg_catalog.pg_roles
     WHERE rolname = 'schemapilot_execution_executor';
    IF executor_oid IS NULL THEN
        CREATE ROLE schemapilot_execution_executor NOLOGIN NOINHERIT NOSUPERUSER
            NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
        SELECT oid INTO executor_oid FROM pg_catalog.pg_roles
         WHERE rolname = 'schemapilot_execution_executor';
    ELSIF EXISTS (
        SELECT 1 FROM pg_catalog.pg_roles
         WHERE oid = executor_oid
           AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
                OR rolreplication OR rolbypassrls OR rolinherit)
    ) THEN
        RAISE EXCEPTION 'incompatible execution executor role';
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_catalog.pg_auth_members
         WHERE member = executor_oid
    ) THEN
        RAISE EXCEPTION 'execution executor role has unexpected memberships';
    END IF;
END
$phase10h_roles$;

CREATE SCHEMA IF NOT EXISTS schemapilot_execution AUTHORIZATION schemapilot_execution_owner;
DO $phase10h_schema$
BEGIN
    IF (SELECT nspowner FROM pg_catalog.pg_namespace WHERE nspname = 'schemapilot_execution')
       IS DISTINCT FROM (SELECT oid FROM pg_catalog.pg_roles
                         WHERE rolname = 'schemapilot_execution_owner') THEN
        RAISE EXCEPTION 'incompatible execution schema owner';
    END IF;
    IF (SELECT version FROM schemapilot_execution.ledger_schema_version
         WHERE singleton IS TRUE) IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION 'incompatible Phase 10G execution ledger version';
    END IF;
END
$phase10h_schema$;

SET LOCAL ROLE schemapilot_execution_owner;

CREATE TABLE IF NOT EXISTS schemapilot_execution.execution_function_version (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    version integer NOT NULL,
    function_body_md5 text NOT NULL CHECK (function_body_md5 ~ '^[0-9a-f]{32}$')
);

DO $phase10h_version_shape$
DECLARE
    actual_columns text[];
    actual_types text[];
    actual_constraints text[];
BEGIN
    SELECT array_agg(column_name::text ORDER BY ordinal_position),
           array_agg(data_type::text ORDER BY ordinal_position)
      INTO actual_columns, actual_types
      FROM information_schema.columns
     WHERE table_schema = 'schemapilot_execution'
       AND table_name = 'execution_function_version';
    IF actual_columns IS DISTINCT FROM ARRAY['singleton', 'version', 'function_body_md5']::text[]
       OR actual_types IS DISTINCT FROM ARRAY['boolean', 'integer', 'text']::text[] THEN
        RAISE EXCEPTION 'incompatible execution function version table';
    END IF;
    IF (SELECT pg_catalog.pg_get_userbyid(relowner) FROM pg_catalog.pg_class
         WHERE oid = 'schemapilot_execution.execution_function_version'::regclass)
       <> 'schemapilot_execution_owner' THEN
        RAISE EXCEPTION 'incompatible execution function version table owner';
    END IF;
    SELECT array_agg(conname::text ORDER BY conname)
      INTO actual_constraints
      FROM pg_catalog.pg_constraint
     WHERE conrelid = 'schemapilot_execution.execution_function_version'::regclass;
    IF actual_constraints IS DISTINCT FROM ARRAY[
        'execution_function_version_function_body_md5_check',
        'execution_function_version_pkey',
        'execution_function_version_singleton_check'
    ]::text[] THEN
        RAISE EXCEPTION 'incompatible execution function version table constraints';
    END IF;
END
$phase10h_version_shape$;

DO $phase10h_function_install$
DECLARE
    function_oid oid;
    existing_body text;
    existing_version integer;
    stored_body_md5 text;
    function_rows integer;
BEGIN
    function_oid := pg_catalog.to_regprocedure(
        'schemapilot_execution.execute_migration_operations(jsonb)'
    );
    SELECT count(*), min(version), min(function_body_md5)
      INTO function_rows, existing_version, stored_body_md5
      FROM schemapilot_execution.execution_function_version;

    IF function_oid IS NOT NULL THEN
        SELECT p.prosrc INTO existing_body FROM pg_catalog.pg_proc p
         WHERE p.oid = function_oid;
        IF function_rows <> 1 OR existing_version <> 1
           OR stored_body_md5 IS DISTINCT FROM md5(existing_body) THEN
            RAISE EXCEPTION 'incompatible existing execution function version';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_proc p
             WHERE p.oid = function_oid
               AND p.proowner = (SELECT oid FROM pg_catalog.pg_roles
                                 WHERE rolname = 'schemapilot_execution_owner')
               AND p.prosecdef
               AND p.proconfig @> ARRAY['search_path=pg_catalog, pg_temp']::text[]
        ) THEN
            RAISE EXCEPTION 'incompatible existing execution function security';
        END IF;
        RETURN;
    END IF;

    IF function_rows <> 0 THEN
        RAISE EXCEPTION 'execution function version record exists without its function';
    END IF;

    EXECUTE $phase10h_ddl$
        CREATE FUNCTION schemapilot_execution.execute_migration_operations(
            p_operations pg_catalog.jsonb
        )
        RETURNS pg_catalog.int4
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        SET lock_timeout = '5s'
        SET statement_timeout = '30s'
        AS $phase10h_body$
        -- schemapilot_phase10h_restricted_execution_v1
        DECLARE
            operation pg_catalog.jsonb;
            kind_name text;
            table_name text;
            column_name text;
            old_name text;
            new_name text;
            index_name text;
            type_name text;
            type_sql text;
            column_json pg_catalog.jsonb;
            column_sql text;
            table_oid oid;
            table_owner oid;
            table_kind "char";
            changed_count integer := 0;
            columns_length integer;
        BEGIN
            IF p_operations IS NULL
               OR pg_catalog.jsonb_typeof(p_operations) IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION 'execution operations must be a JSON array'
                    USING ERRCODE = '22023';
            END IF;
            IF pg_catalog.jsonb_array_length(p_operations) < 1
               OR pg_catalog.jsonb_array_length(p_operations) > 100 THEN
                RAISE EXCEPTION 'execution operation count is outside the supported range'
                    USING ERRCODE = '22023';
            END IF;

            FOR operation IN
                SELECT item.value FROM pg_catalog.jsonb_array_elements(p_operations) AS item(value)
            LOOP
                IF pg_catalog.jsonb_typeof(operation) IS DISTINCT FROM 'object'
                   OR NOT (operation ?& ARRAY['kind', 'table']::text[])
                   OR pg_catalog.jsonb_typeof(operation -> 'kind') IS DISTINCT FROM 'string'
                   OR pg_catalog.jsonb_typeof(operation -> 'table') IS DISTINCT FROM 'string' THEN
                    RAISE EXCEPTION 'execution operation has an invalid shape'
                        USING ERRCODE = '22023';
                END IF;

                kind_name := operation ->> 'kind';
                table_name := operation ->> 'table';
                IF table_name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
                    RAISE EXCEPTION 'execution table identifier is invalid'
                        USING ERRCODE = '22023';
                END IF;

                SELECT c.oid, c.relowner, c.relkind
                  INTO table_oid, table_owner, table_kind
                  FROM pg_catalog.pg_class c
                  JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname = 'bookstore'
                   AND c.relname = table_name
                   AND c.relkind IN ('r', 'p');
                IF table_oid IS NULL THEN
                    RAISE EXCEPTION 'execution table is not an eligible bookstore table'
                        USING ERRCODE = '22023';
                END IF;
                IF table_owner <> (SELECT oid FROM pg_catalog.pg_roles
                                    WHERE rolname = current_user) THEN
                    RAISE EXCEPTION 'execution table is not owned by the protected executor'
                        USING ERRCODE = '42501';
                END IF;

                IF kind_name = 'add_column' THEN
                    IF NOT (operation ?& ARRAY['column', 'data_type']::text[])
                       OR operation - ARRAY['kind', 'table', 'column', 'data_type']::text[]
                          <> '{}'::jsonb
                       OR pg_catalog.jsonb_typeof(operation -> 'column') <> 'string'
                       OR pg_catalog.jsonb_typeof(operation -> 'data_type') <> 'string' THEN
                        RAISE EXCEPTION 'add_column operation has an invalid shape'
                            USING ERRCODE = '22023';
                    END IF;
                    column_name := operation ->> 'column';
                    type_name := operation ->> 'data_type';
                    IF column_name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
                        RAISE EXCEPTION 'execution column identifier is invalid'
                            USING ERRCODE = '22023';
                    END IF;
                    type_sql := CASE type_name
                        WHEN 'TEXT' THEN 'TEXT'
                        WHEN 'INTEGER' THEN 'INTEGER'
                        WHEN 'BIGINT' THEN 'BIGINT'
                        WHEN 'BOOLEAN' THEN 'BOOLEAN'
                        WHEN 'TIMESTAMP WITH TIME ZONE' THEN 'TIMESTAMP WITH TIME ZONE'
                        ELSE NULL
                    END;
                    IF type_sql IS NULL THEN
                        RAISE EXCEPTION 'execution data type is not supported'
                            USING ERRCODE = '22023';
                    END IF;
                    IF EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                                WHERE attrelid = table_oid AND attname = column_name
                                  AND attnum > 0 AND NOT attisdropped) THEN
                        RAISE EXCEPTION 'execution column already exists'
                            USING ERRCODE = '42701';
                    END IF;
                    EXECUTE pg_catalog.format(
                        'ALTER TABLE %I.%I ADD COLUMN %I %s NULL',
                        'bookstore', table_name, column_name, type_sql
                    );

                ELSIF kind_name = 'add_index' THEN
                    IF NOT (operation ?& ARRAY['index_name', 'columns']::text[])
                       OR operation - ARRAY['kind', 'table', 'index_name', 'columns']::text[]
                          <> '{}'::jsonb
                       OR pg_catalog.jsonb_typeof(operation -> 'index_name') <> 'string'
                       OR pg_catalog.jsonb_typeof(operation -> 'columns') <> 'array' THEN
                        RAISE EXCEPTION 'add_index operation has an invalid shape'
                            USING ERRCODE = '22023';
                    END IF;
                    index_name := operation ->> 'index_name';
                    IF index_name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
                        RAISE EXCEPTION 'execution index identifier is invalid'
                            USING ERRCODE = '22023';
                    END IF;
                    columns_length := pg_catalog.jsonb_array_length(operation -> 'columns');
                    IF columns_length < 1 OR columns_length > 32 THEN
                        RAISE EXCEPTION 'execution index column count is invalid'
                            USING ERRCODE = '22023';
                    END IF;
                    column_sql := '';
                    FOR column_json IN
                        SELECT item.value
                          FROM pg_catalog.jsonb_array_elements(operation -> 'columns') AS item(value)
                    LOOP
                        IF pg_catalog.jsonb_typeof(column_json) <> 'string' THEN
                            RAISE EXCEPTION 'execution index column has an invalid type'
                                USING ERRCODE = '22023';
                        END IF;
                        column_name := column_json #>> '{}';
                        IF column_name !~ '^[a-z_][a-z0-9_]{0,62}$'
                           OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                                            WHERE attrelid = table_oid AND attname = column_name
                                              AND attnum > 0 AND NOT attisdropped) THEN
                            RAISE EXCEPTION 'execution index column is not present on the table'
                                USING ERRCODE = '42703';
                        END IF;
                        column_sql := column_sql || CASE WHEN column_sql = '' THEN '' ELSE ', ' END
                                      || pg_catalog.format('%I', column_name);
                    END LOOP;
                    EXECUTE pg_catalog.format(
                        'CREATE INDEX %I ON %I.%I (%s)',
                        index_name, 'bookstore', table_name, column_sql
                    );

                ELSIF kind_name = 'rename_column' THEN
                    IF NOT (operation ?& ARRAY['old_name', 'new_name']::text[])
                       OR operation - ARRAY['kind', 'table', 'old_name', 'new_name']::text[]
                          <> '{}'::jsonb
                       OR pg_catalog.jsonb_typeof(operation -> 'old_name') <> 'string'
                       OR pg_catalog.jsonb_typeof(operation -> 'new_name') <> 'string' THEN
                        RAISE EXCEPTION 'rename_column operation has an invalid shape'
                            USING ERRCODE = '22023';
                    END IF;
                    old_name := operation ->> 'old_name';
                    new_name := operation ->> 'new_name';
                    IF old_name !~ '^[a-z_][a-z0-9_]{0,62}$'
                       OR new_name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
                        RAISE EXCEPTION 'execution column identifier is invalid'
                            USING ERRCODE = '22023';
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                                    WHERE attrelid = table_oid AND attname = old_name
                                      AND attnum > 0 AND NOT attisdropped)
                       OR EXISTS (SELECT 1 FROM pg_catalog.pg_attribute
                                   WHERE attrelid = table_oid AND attname = new_name
                                     AND attnum > 0 AND NOT attisdropped) THEN
                        RAISE EXCEPTION 'execution column rename precondition failed'
                            USING ERRCODE = '42703';
                    END IF;
                    EXECUTE pg_catalog.format(
                        'ALTER TABLE %I.%I RENAME COLUMN %I TO %I',
                        'bookstore', table_name, old_name, new_name
                    );

                ELSIF kind_name = 'rename_table' THEN
                    IF NOT (operation ? 'new_name')
                       OR operation - ARRAY['kind', 'table', 'new_name']::text[] <> '{}'::jsonb
                       OR pg_catalog.jsonb_typeof(operation -> 'new_name') <> 'string' THEN
                        RAISE EXCEPTION 'rename_table operation has an invalid shape'
                            USING ERRCODE = '22023';
                    END IF;
                    new_name := operation ->> 'new_name';
                    IF new_name !~ '^[a-z_][a-z0-9_]{0,62}$' THEN
                        RAISE EXCEPTION 'execution table identifier is invalid'
                            USING ERRCODE = '22023';
                    END IF;
                    IF EXISTS (SELECT 1 FROM pg_catalog.pg_class c
                                JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                                WHERE n.nspname = 'bookstore' AND c.relname = new_name) THEN
                        RAISE EXCEPTION 'execution table rename destination already exists'
                            USING ERRCODE = '42P07';
                    END IF;
                    EXECUTE pg_catalog.format(
                        'ALTER TABLE %I.%I RENAME TO %I',
                        'bookstore', table_name, new_name
                    );
                ELSE
                    RAISE EXCEPTION 'execution operation kind is not supported'
                        USING ERRCODE = '0A000';
                END IF;
                changed_count := changed_count + 1;
            END LOOP;
            RETURN changed_count;
        END
        $phase10h_body$;
    $phase10h_ddl$;

    function_oid := pg_catalog.to_regprocedure(
        'schemapilot_execution.execute_migration_operations(jsonb)'
    );
    SELECT p.prosrc INTO existing_body FROM pg_catalog.pg_proc p WHERE p.oid = function_oid;
    INSERT INTO schemapilot_execution.execution_function_version
        (singleton, version, function_body_md5)
    VALUES (true, 1, md5(existing_body));
END
$phase10h_function_install$;

RESET ROLE;

REVOKE ALL ON SCHEMA schemapilot_execution FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA schemapilot_execution FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA schemapilot_execution FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA schemapilot_execution FROM PUBLIC;
REVOKE ALL ON SCHEMA schemapilot_execution FROM schemapilot_execution_executor;
REVOKE ALL ON ALL TABLES IN SCHEMA schemapilot_execution FROM schemapilot_execution_executor;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA schemapilot_execution FROM schemapilot_execution_executor;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA schemapilot_execution FROM schemapilot_execution_executor;
GRANT USAGE ON SCHEMA schemapilot_execution TO schemapilot_execution_executor;
GRANT EXECUTE ON FUNCTION schemapilot_execution.execute_migration_operations(pg_catalog.jsonb)
    TO schemapilot_execution_executor;

COMMIT;
