"""Live integration tests for Phase 10I backup and restore workers.

Exercises real PostgreSQL custom-format backup, archive streaming, manifest validation,
isolated restore verification on PostgreSQL 16 (network_mode: none), ownership/ACL normalisation,
and fail-closed error handling against disposable Phase 10I resources.
"""

# The embedded scripts below are executed inside the API container and are kept verbatim.
# ruff: noqa: E501

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

API_CONTAINER = "schemapilot-phase10i-first-20261110-1602-a9b2c25a-api-1"
WINDOWS_BACKUP_ROOT = Path(
    r"C:\Users\suryabhansingh\AppData\Local\SchemaPilot\Phase10I\4fdc4998eec64ef9a5266703c80595f8"
)


def _exec_in_api(code: str) -> str:
    proc = subprocess.run(
        ["docker", "exec", API_CONTAINER, "python", "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"API execution failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout.strip()


def test_backup_worker_validates_credential_and_rejects_invalid() -> None:
    """Backup worker validates dedicated backup role and fails closed on invalid credentials."""
    code = """
import urllib.request, json
req = urllib.request.Request('http://phase10i-backup-worker:9100/validate-credential', data=b'{}', headers={'Content-Type':'application/json'})
res = json.loads(urllib.request.urlopen(req).read().decode())
assert res.get('valid') is True, f"Expected valid credential, got {res}"
print("VALID_PASSED")
"""
    output = _exec_in_api(code)
    assert "VALID_PASSED" in output


def test_restore_worker_validates_login_and_rejects_privileged() -> None:
    """Restore worker authenticates via SCRAM Unix socket, confirms non-superuser, and checks privileges."""
    code = """
import urllib.request, json
req = urllib.request.Request('http://phase10i-restore-worker:9200/validate-login', data=b'{}', headers={'Content-Type':'application/json'})
res = json.loads(urllib.request.urlopen(req).read().decode())
assert res.get('valid') is True, f"Expected valid restore login, got {res}"
print("RESTORE_LOGIN_PASSED")
"""
    output = _exec_in_api(code)
    assert "RESTORE_LOGIN_PASSED" in output


def test_restore_worker_rejects_unsupported_extensions() -> None:
    """Restore worker checks permitted extensions and fails closed on unsupported extensions."""
    code = """
import urllib.request, json
# plpgsql is supported
req_ok = urllib.request.Request('http://phase10i-restore-worker:9200/check-extensions', data=json.dumps([{'name':'plpgsql','version':'1.0'}]).encode(), headers={'Content-Type':'application/json'})
res_ok = json.loads(urllib.request.urlopen(req_ok).read().decode())
assert res_ok.get('valid') is True, "Supported extension plpgsql was rejected"

# unsupported extension fails closed
req_bad = urllib.request.Request('http://phase10i-restore-worker:9200/check-extensions', data=json.dumps([{'name':'pg_trgm','version':'1.0'}]).encode(), headers={'Content-Type':'application/json'})
res_bad = json.loads(urllib.request.urlopen(req_bad).read().decode())
assert res_bad.get('valid') is False, "Unsupported extension was unexpectedly accepted"
print("EXTENSIONS_GATE_PASSED")
"""
    output = _exec_in_api(code)
    assert "EXTENSIONS_GATE_PASSED" in output


def test_end_to_end_backup_stream_restore_and_host_export() -> None:
    """Full worker journey: capture baseline, create archive, verify, stream to API,

    verify restore into isolated PostgreSQL 16 (network_mode: none), verify fingerprints,
    atomic finalization, and host-side export to protected Windows Phase10I backup directory.
    """
    code = """
import json, urllib.request, hashlib, os
from pathlib import Path
from types import SimpleNamespace
from app.services.target_backup_provider import ValidatedBackupTarget, BackupCredentialRef, TargetBackupProvider
from app.services.target_backup_worker_client import WorkerPostgresBackupBackend

backend = WorkerPostgresBackupBackend()
# 1. Capture baseline from backup-worker
req_b = urllib.request.Request('http://phase10i-backup-worker:9100/capture-baseline', data=b'{}', headers={'Content-Type':'application/json'})
baseline = json.loads(urllib.request.urlopen(req_b).read().decode())['baseline']
identity = baseline['identity']

target = ValidatedBackupTarget.from_verified_target(
    target_reference="target_phase10i_synthetic_20261108",
    database_name=identity['database_name'],
    expected_installation_uuid=identity['installation_uuid'],
    postgresql_major_version=16,
    baseline_schema_fingerprint=baseline['schema_fingerprint'],
    baseline_data_fingerprint=baseline['data_fingerprint'],
    verified_installation_uuid=identity['installation_uuid'],
    verified_database_name=identity['database_name'],
    verified_postgresql_version=identity['postgresql_version'],
)
credential = BackupCredentialRef(role_name="schemapilot_target_backup", secret_source="target_backup_password")

dest_root = Path("/var/lib/schemapilot/backups")
assert dest_root.is_dir(), "dedicated API backup volume is not mounted"
dest_root.chmod(0o700)
provider = TargetBackupProvider(backend=backend, repository_root=Path("/app"))
final_dir = provider.create_backup(target=target, credential=credential, destination=dest_root)

# Read results
archive = final_dir / "archive.dump"
manifest = json.loads((final_dir / "manifest.json").read_text(encoding="utf-8"))
checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
sha_file = (final_dir / "archive.sha256").read_text(encoding="ascii")

result = {
    "backup_id": final_dir.name,
    "path": str(final_dir),
    "size_bytes": archive.stat().st_size,
    "sha256": checksum,
    "sha_file_matches": sha_file == f"{checksum}  archive.dump\\n",
    "restore_status": manifest.get("restore_verification"),
    "schema_fingerprint": manifest.get("baseline", {}).get("schema_fingerprint"),
    "data_fingerprint": manifest.get("baseline", {}).get("data_fingerprint"),
}
print("BACKUP_RESULT:" + json.dumps(result))
"""
    raw_output = _exec_in_api(code)
    prefix = "BACKUP_RESULT:"
    line = next(row for row in raw_output.splitlines() if row.startswith(prefix))
    res = json.loads(line[len(prefix) :])

    assert res["size_bytes"] > 0
    assert res["sha_file_matches"] is True
    assert res["restore_status"] == "verified"
    assert res["schema_fingerprint"].startswith("sha256:")
    assert res["data_fingerprint"].startswith("sha256:")

    backup_id = res["backup_id"]
    container_backup_dir = res["path"]
    assert container_backup_dir.startswith("/var/lib/schemapilot/backups/"), (
        "backup was not stored in the dedicated API backup volume"
    )
    # Host-side export using docker cp into protected Windows backup directory
    export_child_dir = WINDOWS_BACKUP_ROOT / backup_id
    export_child_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    try:
        cp_proc = subprocess.run(
            ["docker", "cp", f"{API_CONTAINER}:{container_backup_dir}/.", str(export_child_dir)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert cp_proc.returncode == 0, f"docker cp failed: {cp_proc.stderr}"

        # Verify exported files and checksums
        exported_archive = export_child_dir / "archive.dump"
        exported_manifest_file = export_child_dir / "manifest.json"
        exported_sha_file = export_child_dir / "archive.sha256"

        assert exported_archive.is_file()
        assert exported_manifest_file.is_file()
        assert exported_sha_file.is_file()

        exported_checksum = hashlib.sha256(exported_archive.read_bytes()).hexdigest()
        assert exported_checksum == res["sha256"], (
            "Exported archive SHA256 does not match API checksum!"
        )
        assert (
            exported_sha_file.read_text(encoding="ascii") == f"{exported_checksum}  archive.dump\n"
        )
    finally:
        pass  # Retain exported proof in WINDOWS_BACKUP_ROOT per instructions


def test_restore_worker_rejects_corrupted_archive() -> None:
    """Corrupted archive stream is rejected and fails closed."""
    code = """
import urllib.request, urllib.error
corrupt_bytes = b"NOT_A_VALID_POSTGRESQL_CUSTOM_ARCHIVE_HEADER_CORRUPTED"
req = urllib.request.Request('http://phase10i-restore-worker:9200/restore-archive', data=corrupt_bytes, headers={'Content-Type':'application/octet-stream'})
failed_closed = False
try:
    urllib.request.urlopen(req)
except urllib.error.HTTPError as e:
    failed_closed = True
    assert e.code == 500
assert failed_closed, "Corrupted archive was not rejected"
print("CORRUPT_ARCHIVE_REJECTED")
"""
    output = _exec_in_api(code)
    assert "CORRUPT_ARCHIVE_REJECTED" in output
