CREATE ROLE schemapilot_target_inspector
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
SET password_encryption = 'scram-sha-256';
DO $inspector_password$
DECLARE
    inspector_secret text;
BEGIN
    inspector_secret := pg_catalog.pg_read_file(
        '/run/secrets/target_inspector_password', 0, 1024, true
    );
    IF inspector_secret IS NULL
       OR inspector_secret = ''
       OR inspector_secret ~ E'[\r\n]'
       OR length(inspector_secret) < 32 THEN
        RAISE EXCEPTION 'invalid target inspector credential file';
    END IF;
    EXECUTE format(
        'ALTER ROLE schemapilot_target_inspector PASSWORD %L',
        inspector_secret
    );
END
$inspector_password$;

CREATE SCHEMA bookstore;
CREATE TABLE bookstore.phase10i_probe (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    description text NOT NULL
);
INSERT INTO bookstore.phase10i_probe(description)
VALUES ('synthetic disposable Phase 10I target row');

CREATE SCHEMA schemapilot_metadata;
CREATE TABLE schemapilot_metadata.target_instance (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    installation_uuid uuid NOT NULL UNIQUE,
    logical_target_name text NOT NULL
);
COPY schemapilot_metadata.target_instance(installation_uuid, logical_target_name)
FROM '/run/secrets/target_identity_marker' WITH (FORMAT csv);

GRANT CONNECT ON DATABASE schemapilot_phase10i_target TO schemapilot_target_inspector;
GRANT USAGE ON SCHEMA bookstore, schemapilot_metadata TO schemapilot_target_inspector;
GRANT SELECT ON ALL TABLES IN SCHEMA bookstore, schemapilot_metadata
TO schemapilot_target_inspector;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA bookstore, schemapilot_metadata
TO schemapilot_target_inspector;
