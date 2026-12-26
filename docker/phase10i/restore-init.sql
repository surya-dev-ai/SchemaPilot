CREATE ROLE schemapilot_phase10i_restore LOGIN NOINHERIT CREATEDB NOSUPERUSER NOCREATEROLE NOREPLICATION NOBYPASSRLS;
SET password_encryption = 'scram-sha-256';
DO $restore_password$
DECLARE
    restore_secret text;
BEGIN
    restore_secret := pg_catalog.pg_read_file(
        '/run/secrets/restore_password', 0, 1024, true
    );
    IF restore_secret IS NULL
       OR restore_secret = ''
       OR restore_secret ~ E'[\r\n]'
       OR length(restore_secret) < 32 THEN
        RAISE EXCEPTION 'invalid restore credential file';
    END IF;
    EXECUTE format(
        'ALTER ROLE schemapilot_phase10i_restore PASSWORD %L',
        restore_secret
    );
END
$restore_password$;
