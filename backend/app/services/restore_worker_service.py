"""Dedicated restricted restore worker service for Phase 10I.

Runs inside the restore-worker container on network 'restore-control' only.
Communicates with restore-db exclusively via the shared Unix domain socket volume
'/var/run/postgresql'.
Has no target network access and no Docker socket access.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SOCKET_DIR = "/var/run/postgresql"
RESTORE_ROLE = "schemapilot_phase10i_restore"
BOOTSTRAP_ROLE = "postgres"
RESTORE_SECRET = Path(
    os.environ.get("PHASE10I_RESTORE_SECRET_FILE", "/run/secrets/restore_password")
)
BOOTSTRAP_SECRET = Path(
    os.environ.get("PHASE10I_BOOTSTRAP_SECRET_FILE", "/run/secrets/restore_bootstrap_password")
)
WORKER_PORT = int(os.environ.get("PHASE10I_WORKER_PORT", "9200"))
SUPPORTED_EXTENSIONS = {"plpgsql": {"version": "1.0", "schema": "pg_catalog"}}
ARCHIVE_PATH = Path("/tmp/schemapilot_restore.dump")


def _read_restore_secret() -> str:
    if not RESTORE_SECRET.is_file():
        raise RuntimeError("restore secret file missing")
    pwd = RESTORE_SECRET.read_text(encoding="ascii").strip()
    if len(pwd) < 32 or "\n" in pwd or "\r" in pwd:
        raise RuntimeError("invalid restore secret content")
    return pwd


def _read_bootstrap_secret() -> str:
    if not BOOTSTRAP_SECRET.is_file():
        raise RuntimeError("bootstrap secret file missing")
    pwd = BOOTSTRAP_SECRET.read_text(encoding="ascii").strip()
    if len(pwd) < 32 or "\n" in pwd or "\r" in pwd:
        raise RuntimeError("invalid bootstrap secret content")
    return pwd


def _restore_psql(database: str, sql: str) -> str:
    pwd = _read_restore_secret()
    env = dict(os.environ, PGPASSWORD=pwd, PGHOST=SOCKET_DIR)
    proc = subprocess.run(
        [
            "psql",
            "-h",
            SOCKET_DIR,
            "-U",
            RESTORE_ROLE,
            "-d",
            database,
            "-X",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "--no-password",
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"restore psql failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _bootstrap_psql(database: str, sql: str) -> str:
    pwd = _read_bootstrap_secret()
    env = dict(os.environ, PGPASSWORD=pwd, PGHOST=SOCKET_DIR)
    proc = subprocess.run(
        [
            "psql",
            "-h",
            SOCKET_DIR,
            "-U",
            BOOTSTRAP_ROLE,
            "-d",
            database,
            "-X",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "--no-password",
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"bootstrap psql failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def validate_restore_login() -> bool:
    query = """
SELECT json_build_object(
  'role_name', current_user,
  'superuser', r.rolsuper,
  'createdb', r.rolcreatedb,
  'createrole', r.rolcreaterole,
  'replication', r.rolreplication,
  'bypassrls', r.rolbypassrls,
  'inherit', r.rolinherit,
  'no_memberships', NOT EXISTS (
    SELECT 1 FROM pg_auth_members WHERE member = r.oid
  ),
  'postgresql_version', current_setting('server_version')
)::text
FROM pg_roles r WHERE r.rolname = current_user;
"""
    try:
        raw = _restore_psql("postgres", query)
        identity = json.loads(raw)
        return (
            identity.get("role_name") == RESTORE_ROLE
            and identity.get("superuser") is False
            and identity.get("createdb") is True
            and identity.get("createrole") is False
            and identity.get("replication") is False
            and identity.get("bypassrls") is False
            and identity.get("inherit") is False
            and identity.get("no_memberships") is True
            and str(identity.get("postgresql_version", "")).startswith("16.")
        )
    except Exception:
        return False


def check_permitted_extensions(requirements: list[dict[str, str]] | None = None) -> bool:
    query = """
SELECT COALESCE(json_object_agg(name, versions), '{}'::json)::text
FROM (
  SELECT name, json_object_agg(version, trusted) AS versions
  FROM pg_available_extension_versions
  GROUP BY name
) AS available;
"""
    raw = _bootstrap_psql("postgres", query)
    available = json.loads(raw)
    reqs = requirements or [{"name": "plpgsql", "version": "1.0"}]
    for req in reqs:
        name = req.get("name", "")
        ver = req.get("version", "")
        if name not in SUPPORTED_EXTENSIONS:
            return False
        if ver != SUPPORTED_EXTENSIONS[name]["version"]:
            return False
        avail_versions = available.get(name, {})
        if ver not in avail_versions or avail_versions[ver] is not True:
            return False
    return True


def _prepare_restore_database(database_name: str) -> None:
    pwd = _read_bootstrap_secret()
    env = dict(os.environ, PGPASSWORD=pwd, PGHOST=SOCKET_DIR)
    proc = subprocess.run(
        [
            "createdb",
            "-h",
            SOCKET_DIR,
            "--no-password",
            f"--username={BOOTSTRAP_ROLE}",
            f"--owner={RESTORE_ROLE}",
            "--template=template0",
            database_name,
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"createdb failed: {proc.stderr.strip()}")


def _drop_restore_database(database_name: str) -> None:
    pwd = _read_restore_secret()
    env = dict(os.environ, PGPASSWORD=pwd, PGHOST=SOCKET_DIR)
    subprocess.run(
        [
            "dropdb",
            "-h",
            SOCKET_DIR,
            "--force",
            "--if-exists",
            "--no-password",
            f"--username={RESTORE_ROLE}",
            database_name,
        ],
        capture_output=True,
        env=env,
        timeout=30,
    )


def _assert_restore_object_ownership(database_name: str) -> None:
    query = f"""
WITH app_schemas AS (
  SELECT oid, nspname, nspowner
  FROM pg_namespace
  WHERE nspname IN ('bookstore', 'schemapilot_metadata')
), owned_objects AS (
  SELECT pg_get_userbyid(nspowner) AS owner FROM app_schemas
  UNION ALL
  SELECT pg_get_userbyid(c.relowner)
  FROM pg_class c JOIN app_schemas n ON n.oid = c.relnamespace
  UNION ALL
  SELECT pg_get_userbyid(p.proowner)
  FROM pg_proc p JOIN app_schemas n ON n.oid = p.pronamespace
  UNION ALL
  SELECT pg_get_userbyid(t.typowner)
  FROM pg_type t JOIN app_schemas n ON n.oid = t.typnamespace
  UNION ALL
  SELECT pg_get_userbyid(e.extowner)
  FROM pg_extension e
  WHERE NOT (
    -- The built-in plpgsql 1.0 extension in pg_catalog is created by initdb and
    -- owned by the bootstrap superuser; it is verified separately below.
    e.extname = 'plpgsql'
    AND e.extversion = '1.0'
    AND e.extnamespace = 'pg_catalog'::regnamespace
    AND pg_get_userbyid(e.extowner) IN ('{BOOTSTRAP_ROLE}', '{RESTORE_ROLE}')
  )
  UNION ALL
  SELECT pg_get_userbyid(d.datdba)
  FROM pg_database d
  WHERE d.datname = current_database()
), acl_entries AS (
  SELECT acl.grantee, acl.privilege_type
  FROM pg_namespace n
  CROSS JOIN LATERAL aclexplode(n.nspacl) acl
  WHERE n.oid IN (SELECT oid FROM app_schemas) AND n.nspacl IS NOT NULL
  UNION ALL
  SELECT acl.grantee, acl.privilege_type
  FROM pg_class c
  JOIN app_schemas n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL aclexplode(c.relacl) acl
  WHERE c.relacl IS NOT NULL
  UNION ALL
  SELECT acl.grantee, acl.privilege_type
  FROM pg_proc p
  JOIN app_schemas n ON n.oid = p.pronamespace
  CROSS JOIN LATERAL aclexplode(p.proacl) acl
  WHERE p.proacl IS NOT NULL
), database_acl_entries AS (
  SELECT acl.grantee, acl.privilege_type
  FROM pg_database d
  CROSS JOIN LATERAL aclexplode(
    COALESCE(d.datacl, acldefault('d', d.datdba))
  ) acl
  WHERE d.datname = current_database()
)
SELECT json_build_object(
  'database_name', current_database(),
  'restore_role', current_user,
  'application_schema_count', (SELECT count(*) FROM app_schemas),
  'plpgsql_count', (
    SELECT count(*) FROM pg_extension e
    WHERE e.extname = 'plpgsql' AND e.extversion = '1.0'
      AND e.extnamespace = 'pg_catalog'::regnamespace
  ),
  'unexpected_owner_count', (
    SELECT count(*) FROM owned_objects WHERE owner <> '{RESTORE_ROLE}'
  ),
  'unexpected_grant_count', (
    SELECT count(*) FROM acl_entries
    WHERE grantee <> (SELECT oid FROM pg_roles WHERE rolname = '{RESTORE_ROLE}')
  ),
  'unexpected_database_grant_count', (
    SELECT count(*) FROM database_acl_entries
    WHERE grantee <> (SELECT oid FROM pg_roles WHERE rolname = '{RESTORE_ROLE}')
      AND NOT (grantee = 0 AND privilege_type IN ('CONNECT', 'TEMPORARY'))
  )
)::text;
"""
    raw = _restore_psql(database_name, query)
    values = json.loads(raw)
    valid = (
        values.get("database_name") == database_name
        and values.get("restore_role") == RESTORE_ROLE
        and values.get("application_schema_count") == 2
        and values.get("plpgsql_count") == 1
        and values.get("unexpected_owner_count") == 0
        and values.get("unexpected_grant_count") == 0
        and values.get("unexpected_database_grant_count") == 0
    )
    if not valid:
        raise RuntimeError(f"restore ownership or privilege verification failed: {values}")


def _restore_schema_fingerprint(database_name: str) -> str:
    pwd = _read_restore_secret()
    env = dict(os.environ, PGPASSWORD=pwd, PGHOST=SOCKET_DIR)
    proc = subprocess.run(
        [
            "pg_dump",
            "-h",
            SOCKET_DIR,
            "--schema-only",
            "--no-owner",
            "--no-acl",
            "--schema=bookstore",
            "--schema=schemapilot_metadata",
            "--no-password",
            f"--username={RESTORE_ROLE}",
            f"--dbname={database_name}",
        ],
        capture_output=True,
        env=env,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError("restore schema fingerprint failed")
    dump = re.sub(rb"(?m)^\\(?:un)?restrict [^\r\n]+(?:\r?\n|$)", b"", proc.stdout)
    return "sha256:" + hashlib.sha256(dump).hexdigest()


def _restore_data_summary(database_name: str) -> tuple[str, dict[str, int]]:
    table_query = (
        "SELECT schemaname || E'\\t' || tablename FROM pg_tables "
        "WHERE schemaname='bookstore' ORDER BY tablename;"
    )
    tables = _restore_psql(database_name, table_query).splitlines()
    rows = []
    row_counts: dict[str, int] = {}
    for row in tables:
        if not row.strip():
            continue
        schema, table = row.strip().split("\t")
        quoted_schema = '"' + schema.replace('"', '""') + '"'
        quoted_table = '"' + table.replace('"', '""') + '"'
        t_sql = (
            f"SELECT count(*), md5(COALESCE(string_agg(to_jsonb(t)::text, "
            f"E'\\n' ORDER BY to_jsonb(t)::text), '')) FROM "
            f"{quoted_schema}.{quoted_table} AS t;"
        )
        res = _restore_psql(database_name, t_sql).strip()
        cnt_str, hash_str = res.split("|") if "|" in res else res.split("\t")
        row_counts[f"{schema}.{table}"] = int(cnt_str)
        rows.append(f"{schema}.{table}\t{cnt_str}\t{hash_str}")
    data_fingerprint = "sha256:" + hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()
    return data_fingerprint, row_counts


def _restore_sequence_summary(database_name: str) -> list[dict[str, Any]]:
    sql = (
        "SELECT COALESCE(json_agg(json_build_object("
        "'name', schemaname || '.' || sequencename, 'data_type', data_type, "
        "'start_value', start_value, 'minimum', min_value, 'maximum', max_value, "
        "'increment', increment_by, 'cycle', cycle, 'last_value', last_value) "
        "ORDER BY schemaname, sequencename), '[]'::json)::text "
        "FROM pg_sequences WHERE schemaname='bookstore';"
    )
    return json.loads(_restore_psql(database_name, sql))


def _restore_extensions(database_name: str) -> list[dict[str, Any]]:
    sql = (
        "SELECT COALESCE(json_agg(json_build_object('name', extname, "
        "'version', extversion) ORDER BY extname), '[]'::json)::text "
        "FROM pg_extension;"
    )
    return json.loads(_restore_psql(database_name, sql))


def restore_archive(
    archive_bytes: bytes, expected_extensions: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    if ARCHIVE_PATH.exists():
        ARCHIVE_PATH.unlink()
    ARCHIVE_PATH.write_bytes(archive_bytes)

    # 1. Inspect TOC
    proc_list = subprocess.run(
        ["pg_restore", "--list", str(ARCHIVE_PATH)],
        capture_output=True,
        timeout=30,
    )
    if proc_list.returncode != 0:
        raise RuntimeError("pg_restore --list failed on supplied archive")

    # Filter out extension creation from TOC to prevent duplicate installation
    toc_lines = proc_list.stdout.splitlines()
    filtered_lines = [
        line for line in toc_lines if not re.search(rb";\s*\d+;\s+\d+\s+\d+\s+EXTENSION\s+-", line)
    ]
    toc_file = Path(f"/tmp/phase10i_restore_{uuid.uuid4().hex[:12]}.list")
    toc_file.write_bytes(b"\n".join(filtered_lines) + b"\n")

    restore_db_name = f"sp_restore_{uuid.uuid4().hex[:16]}"
    try:
        # Pre-check extensions
        if not check_permitted_extensions(expected_extensions):
            raise RuntimeError("unsupported extensions in archive")

        # Prepare database
        _prepare_restore_database(restore_db_name)

        # Install extensions
        for ext in expected_extensions or [{"name": "plpgsql", "version": "1.0"}]:
            name = ext["name"]
            cfg = SUPPORTED_EXTENSIONS[name]
            install_sql = (
                f"CREATE EXTENSION IF NOT EXISTS {name} "
                f"WITH SCHEMA {cfg['schema']} VERSION '{cfg['version']}';"
            )
            _restore_psql(restore_db_name, install_sql)

        # Restore archive
        pwd = _read_restore_secret()
        env = dict(os.environ, PGPASSWORD=pwd, PGHOST=SOCKET_DIR)
        proc_restore = subprocess.run(
            [
                "pg_restore",
                "-h",
                SOCKET_DIR,
                "--exit-on-error",
                "--no-owner",
                "--no-acl",
                "--no-password",
                f"--username={RESTORE_ROLE}",
                f"--dbname={restore_db_name}",
                f"--use-list={toc_file}",
                str(ARCHIVE_PATH),
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        if proc_restore.returncode != 0:
            raise RuntimeError(f"pg_restore failed: {proc_restore.stderr.strip()}")

        # Verify restored objects
        identity_sql = """
SELECT json_build_object(
  'database_name', current_database(),
  'postgresql_version', current_setting('server_version'),
  'identity_marker_count', (SELECT count(*) FROM schemapilot_metadata.target_instance),
  'installation_uuid', (SELECT installation_uuid::text
                        FROM schemapilot_metadata.target_instance LIMIT 1),
  'logical_target_name', (SELECT logical_target_name
                          FROM schemapilot_metadata.target_instance LIMIT 1)
)::text;
"""
        identity = json.loads(_restore_psql(restore_db_name, identity_sql))
        _assert_restore_object_ownership(restore_db_name)
        schema_fingerprint = _restore_schema_fingerprint(restore_db_name)
        data_fingerprint, row_counts = _restore_data_summary(restore_db_name)
        sequences = _restore_sequence_summary(restore_db_name)
        extensions = _restore_extensions(restore_db_name)

        return {
            "status": "ok",
            "isolated_restore_verified": True,
            "restore_database_name": restore_db_name,
            "installation_uuid": identity.get("installation_uuid"),
            "logical_target_name": identity.get("logical_target_name"),
            "identity_marker_count": identity.get("identity_marker_count"),
            "postgresql_version": identity.get("postgresql_version"),
            "schema_fingerprint": schema_fingerprint,
            "data_fingerprint": data_fingerprint,
            "row_counts": row_counts,
            "sequence_summary": sequences,
            "extensions": extensions,
        }
    finally:
        if toc_file.exists():
            toc_file.unlink()
        _drop_restore_database(restore_db_name)
        if ARCHIVE_PATH.exists():
            ARCHIVE_PATH.unlink()


class RestoreWorkerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","worker":"restore-worker"}')
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        try:
            if self.path == "/validate-login":
                valid = validate_restore_login()
                self._send_json({"valid": valid})
            elif self.path == "/check-extensions":
                length = int(self.headers.get("Content-Length", 0))
                reqs = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else None
                valid = check_permitted_extensions(reqs)
                self._send_json({"valid": valid})
            elif self.path == "/restore-archive":
                length = int(self.headers.get("Content-Length", 0))
                if length <= 0 or length > 50 * 1024 * 1024:
                    raise RuntimeError("invalid or oversized archive payload")
                archive_bytes = self.rfile.read(length)
                result = restore_archive(archive_bytes)
                self._send_json(result)
            elif self.path == "/cleanup":
                if ARCHIVE_PATH.exists():
                    ARCHIVE_PATH.unlink()
                self._send_json({"status": "ok"})
            else:
                self.send_response(404)
                self.end_headers()
        except Exception as exc:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))

    def _send_json(self, data: dict[str, Any]) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", WORKER_PORT), RestoreWorkerHandler)
    print(f"Restore worker listening on port {WORKER_PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
