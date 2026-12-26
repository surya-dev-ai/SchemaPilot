#!/bin/sh
set -eu

LC_ALL=C
inspector_password=
target_instance_uuid=
inspector_password_file=/run/phase8b-secrets/target_inspector_password
target_instance_uuid_file=/run/phase8b-secrets/target_instance_uuid

if IFS= read -r inspector_password < "$inspector_password_file" || [ -n "$inspector_password" ]; then
    :
else
    exit 1
fi
if IFS= read -r target_instance_uuid < "$target_instance_uuid_file" || [ -n "$target_instance_uuid" ]; then
    :
else
    exit 1
fi

inspector_password_bytes=$(wc -c < "$inspector_password_file")
target_instance_uuid_bytes=$(wc -c < "$target_instance_uuid_file")
[ "$inspector_password_bytes" -eq "${#inspector_password}" ] || exit 1
[ "$target_instance_uuid_bytes" -eq 36 ] || exit 1
case "$inspector_password" in
    ''|*[!A-Za-z0-9_+=/-]*) exit 1 ;;
esac
printf '%s\n' "$target_instance_uuid" | grep -Eq '^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$' || exit 1

psql --set=ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL

REVOKE ALL PRIVILEGES ON DATABASE schemapilot_target FROM PUBLIC;

CREATE ROLE schemapilot_target_inspector
    LOGIN
    NOSUPERUSER
    NOCREATEDB
    NOCREATEROLE
    NOREPLICATION
    NOBYPASSRLS
    NOINHERIT
    CONNECTION LIMIT 5
    PASSWORD '$inspector_password';

GRANT CONNECT ON DATABASE schemapilot_target TO schemapilot_target_inspector;
ALTER ROLE schemapilot_target_inspector SET default_transaction_read_only = on;

REVOKE ALL PRIVILEGES ON SCHEMA public FROM PUBLIC;
REVOKE ALL PRIVILEGES ON SCHEMA bookstore FROM PUBLIC;
GRANT USAGE ON SCHEMA bookstore TO schemapilot_target_inspector;
GRANT SELECT ON ALL TABLES IN SCHEMA bookstore TO schemapilot_target_inspector;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA bookstore TO schemapilot_target_inspector;

ALTER DEFAULT PRIVILEGES FOR ROLE schemapilot_target_bootstrap IN SCHEMA bookstore
    GRANT SELECT ON TABLES TO schemapilot_target_inspector;
ALTER DEFAULT PRIVILEGES FOR ROLE schemapilot_target_bootstrap IN SCHEMA bookstore
    GRANT SELECT ON SEQUENCES TO schemapilot_target_inspector;

CREATE SCHEMA schemapilot_metadata AUTHORIZATION schemapilot_target_bootstrap;
REVOKE ALL PRIVILEGES ON SCHEMA schemapilot_metadata FROM PUBLIC;
CREATE TABLE schemapilot_metadata.target_instance (
    installation_uuid uuid PRIMARY KEY,
    logical_target_name text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT TIMESTAMPTZ '2026-01-01 00:00:00+00',
    CONSTRAINT target_instance_expected_name
        CHECK (logical_target_name = 'schemapilot_target')
);
INSERT INTO schemapilot_metadata.target_instance (installation_uuid, logical_target_name)
VALUES ('$target_instance_uuid'::uuid, 'schemapilot_target');
GRANT USAGE ON SCHEMA schemapilot_metadata TO schemapilot_target_inspector;
GRANT SELECT ON TABLE schemapilot_metadata.target_instance TO schemapilot_target_inspector;

SQL

unset inspector_password target_instance_uuid
