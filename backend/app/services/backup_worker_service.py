"""Dedicated restricted backup worker service for Phase 10I.

Runs inside the backup-worker container on networks 'backup-control' and 'target'.
Does not have restore credentials, Docker socket access, or arbitrary shell/SQL interfaces.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

TARGET_HOST = os.environ.get("PHASE10I_TARGET_HOST", "phase10i-target")
TARGET_PORT = int(os.environ.get("PHASE10I_TARGET_PORT", "5432"))
TARGET_DB = os.environ.get("PHASE10I_TARGET_DB", "schemapilot_phase10i_target")
BACKUP_ROLE = os.environ.get("PHASE10I_TARGET_BACKUP_USER", "schemapilot_target_backup")
SECRET_FILE = Path(
    os.environ.get("PHASE10I_BACKUP_SECRET_FILE", "/run/secrets/target_backup_password")
)
WORKER_PORT = int(os.environ.get("PHASE10I_WORKER_PORT", "9100"))
ARCHIVE_PATH = Path("/tmp/schemapilot_backup.dump")


def _read_secret() -> str:
    if not SECRET_FILE.is_file():
        raise RuntimeError("backup secret file is missing")
    password = SECRET_FILE.read_text(encoding="ascii").strip()
    if len(password) < 32 or "\n" in password or "\r" in password:
        raise RuntimeError("invalid backup secret file content")
    return password


def _run_psql(sql: str) -> str:
    pwd = _read_secret()
    env = dict(os.environ, PGPASSWORD=pwd)
    proc = subprocess.run(
        [
            "psql",
            "-h",
            TARGET_HOST,
            "-p",
            str(TARGET_PORT),
            "-U",
            BACKUP_ROLE,
            "-d",
            TARGET_DB,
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
        raise RuntimeError(f"psql query failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def validate_credential() -> bool:
    sql = f"""
SELECT current_user = '{BACKUP_ROLE}'
AND current_database() = '{TARGET_DB}'
AND current_setting('server_version_num')::integer / 10000 = 16
AND has_database_privilege(current_user, current_database(), 'CONNECT')
AND NOT has_database_privilege(current_user, current_database(), 'CREATE')
AND has_schema_privilege(current_user, 'bookstore', 'USAGE')
AND has_schema_privilege(current_user, 'schemapilot_metadata', 'USAGE')
AND NOT has_schema_privilege(current_user, 'bookstore', 'CREATE')
AND NOT has_schema_privilege(current_user, 'schemapilot_metadata', 'CREATE')
AND NOT EXISTS (SELECT 1 FROM pg_class c
JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname IN ('bookstore','schemapilot_metadata')
AND c.relkind IN ('r','p') AND (pg_get_userbyid(c.relowner)=current_user
OR NOT has_table_privilege(current_user,c.oid,'SELECT')
OR has_table_privilege(current_user,c.oid,'INSERT')
OR has_table_privilege(current_user,c.oid,'UPDATE')
OR has_table_privilege(current_user,c.oid,'DELETE')
OR has_table_privilege(current_user,c.oid,'TRUNCATE')))
AND NOT EXISTS (SELECT 1 FROM pg_class c
JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname IN ('bookstore','schemapilot_metadata') AND c.relkind='S'
AND (NOT has_sequence_privilege(current_user,c.oid,'SELECT')
OR has_sequence_privilege(current_user,c.oid,'UPDATE')
OR has_sequence_privilege(current_user,c.oid,'USAGE')))
AND NOT (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication
OR rolbypassrls FROM pg_roles WHERE rolname=current_user);
"""
    try:
        res = _run_psql(sql)
        return res == "t"
    except Exception:
        return False


def _normalize_schema_dump(content: bytes) -> bytes:
    return re.sub(rb"(?m)^\\(?:un)?restrict [^\r\n]+(?:\r?\n|$)", b"", content)


def capture_baseline() -> dict[str, Any]:
    identity_sql = """
SELECT json_build_object(
  'database_name', current_database(),
  'role_name', current_user,
  'postgresql_version', current_setting('server_version'),
  'server_address', inet_server_addr()::text,
  'identity_marker_count', (SELECT count(*) FROM schemapilot_metadata.target_instance),
  'installation_uuid', (SELECT installation_uuid::text
                        FROM schemapilot_metadata.target_instance LIMIT 1),
  'logical_target_name', (SELECT logical_target_name
                          FROM schemapilot_metadata.target_instance LIMIT 1)
)::text;
"""
    identity = json.loads(_run_psql(identity_sql))

    pwd = _read_secret()
    env = dict(os.environ, PGPASSWORD=pwd)
    proc_dump = subprocess.run(
        [
            "pg_dump",
            "--schema-only",
            "--no-owner",
            "--no-acl",
            "--schema=bookstore",
            "--schema=schemapilot_metadata",
            "--no-password",
            "-h",
            TARGET_HOST,
            "-p",
            str(TARGET_PORT),
            "-U",
            BACKUP_ROLE,
            "-d",
            TARGET_DB,
        ],
        capture_output=True,
        env=env,
        timeout=30,
    )
    if proc_dump.returncode != 0:
        raise RuntimeError("schema dump failed")
    schema_dump = _normalize_schema_dump(proc_dump.stdout)
    schema_fingerprint = "sha256:" + hashlib.sha256(schema_dump).hexdigest()

    # Table data summary
    table_query = (
        "SELECT schemaname || E'\\t' || tablename FROM pg_tables "
        "WHERE schemaname='bookstore' ORDER BY tablename;"
    )
    tables = _run_psql(table_query).splitlines()
    rows = []
    row_counts: dict[str, int] = {}
    for row in tables:
        if not row.strip():
            continue
        schema, table = row.strip().split("\t")
        if schema != "bookstore" or not table or "\x00" in table:
            continue
        quoted_schema = '"' + schema.replace('"', '""') + '"'
        quoted_table = '"' + table.replace('"', '""') + '"'
        t_sql = (
            f"SELECT count(*), md5(COALESCE(string_agg(to_jsonb(t)::text, "
            f"E'\\n' ORDER BY to_jsonb(t)::text), '')) FROM "
            f"{quoted_schema}.{quoted_table} AS t;"
        )
        res = _run_psql(t_sql).strip()
        cnt_str, hash_str = res.split("|") if "|" in res else res.split("\t")
        row_counts[f"{schema}.{table}"] = int(cnt_str)
        rows.append(f"{schema}.{table}\t{cnt_str}\t{hash_str}")

    data_fingerprint = "sha256:" + hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()

    seq_sql = (
        "SELECT COALESCE(json_agg(json_build_object("
        "'name', schemaname || '.' || sequencename, 'data_type', data_type, "
        "'start_value', start_value, 'minimum', min_value, 'maximum', max_value, "
        "'increment', increment_by, 'cycle', cycle, 'last_value', last_value) "
        "ORDER BY schemaname, sequencename), '[]'::json)::text "
        "FROM pg_sequences WHERE schemaname='bookstore';"
    )
    sequences = json.loads(_run_psql(seq_sql))

    ext_sql = (
        "SELECT COALESCE(json_agg(json_build_object('name', extname, "
        "'version', extversion) ORDER BY extname), '[]'::json)::text "
        "FROM pg_extension;"
    )
    extensions = json.loads(_run_psql(ext_sql))

    return {
        "identity": identity,
        "schema_fingerprint": schema_fingerprint,
        "data_fingerprint": data_fingerprint,
        "row_counts": row_counts,
        "sequence_summary": sequences,
        "extensions": extensions,
    }


def create_archive() -> dict[str, Any]:
    pwd = _read_secret()
    env = dict(os.environ, PGPASSWORD=pwd)
    if ARCHIVE_PATH.exists():
        ARCHIVE_PATH.unlink()

    proc = subprocess.run(
        [
            "pg_dump",
            "--format=custom",
            "--no-owner",
            "--no-acl",
            "--no-password",
            "-h",
            TARGET_HOST,
            "-p",
            str(TARGET_PORT),
            "-U",
            BACKUP_ROLE,
            "-d",
            TARGET_DB,
            "-f",
            str(ARCHIVE_PATH),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pg_dump failed: {proc.stderr.strip()}")

    if not ARCHIVE_PATH.is_file() or ARCHIVE_PATH.stat().st_size <= 0:
        raise RuntimeError("backup archive file is missing or empty")

    # Verify TOC with pg_restore --list
    proc_list = subprocess.run(
        ["pg_restore", "--list", str(ARCHIVE_PATH)],
        capture_output=True,
        timeout=30,
    )
    if proc_list.returncode != 0:
        raise RuntimeError("pg_restore --list failed on newly created archive")

    toc = proc_list.stdout
    if not (b"SCHEMA - bookstore" in toc and b"SCHEMA - schemapilot_metadata" in toc):
        raise RuntimeError("archive TOC missing expected application schemas")

    content = ARCHIVE_PATH.read_bytes()
    checksum = hashlib.sha256(content).hexdigest()
    return {
        "status": "ok",
        "sha256": checksum,
        "size_bytes": len(content),
        "format": "postgresql-custom",
    }


def verify_archive() -> bool:
    if not ARCHIVE_PATH.is_file() or ARCHIVE_PATH.stat().st_size <= 0:
        return False
    proc = subprocess.run(
        ["pg_restore", "--list", str(ARCHIVE_PATH)],
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        return False
    toc = proc.stdout
    return (
        b"SCHEMA - bookstore" in toc
        and b"SCHEMA - schemapilot_metadata" in toc
        and b"target_instance" in toc
        and b"TABLE DATA bookstore" in toc
    )


class BackupWorkerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass  # Quiet logs

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","worker":"backup-worker"}')
        elif self.path == "/download-archive":
            if not ARCHIVE_PATH.is_file():
                self.send_response(404)
                self.end_headers()
                return
            content = ARCHIVE_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self) -> None:
        try:
            if self.path == "/validate-credential":
                valid = validate_credential()
                self._send_json({"valid": valid})
            elif self.path == "/capture-baseline":
                baseline = capture_baseline()
                self._send_json({"status": "ok", "baseline": baseline})
            elif self.path == "/create-archive":
                result = create_archive()
                self._send_json(result)
            elif self.path == "/verify-archive":
                valid = verify_archive()
                self._send_json({"valid": valid})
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
    server = ThreadingHTTPServer(("0.0.0.0", WORKER_PORT), BackupWorkerHandler)
    print(f"Backup worker listening on port {WORKER_PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
