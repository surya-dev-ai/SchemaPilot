"""Fail-closed creation and verification of independent target logical backups."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine.url import make_url

from app.core.config import get_settings

TARGET_DATABASE = "schemapilot_target"
TARGET_HOST = "127.0.0.1"
TARGET_HOST_PORT = 5436
TARGET_CONTAINER = "schemapilot-target-db"
TARGET_NETWORK = "schemapilot-target-net"
BACKUP_ROLE = "schemapilot_target_backup"
BACKUP_ROLE_POLICY = {
    "login": True,
    "connect": True,
    "schema_usage": ["bookstore", "schemapilot_metadata"],
    "table_select": True,
    "sequence_select": True,
    "large_object_select": False,
    "superuser": False,
    "createdb": False,
    "createrole": False,
    "table_write": False,
    "owns_objects": False,
}
_SAFE_METADATA_KEYS = {
    "logical_target_name",
    "database_name",
    "postgresql_version",
    "pg_dump_version",
    "schema_fingerprint",
    "row_counts",
    "data_fingerprints",
    "total_rows",
    "sequence_summary",
    "extensions",
    "identity_verified",
    "backup_role",
    "backup_privileges",
}
_SECRET_KEY = re.compile(r"password|secret|uuid|credential|database.?url|connection.?string", re.I)


class TargetBackupError(RuntimeError):
    """Safe backup error; messages are stable codes, never subprocess details."""


@dataclass(frozen=True)
class BackupConfiguration:
    enabled: bool
    backup_directory: Path
    repository_root: Path
    database_name: str
    database_host: str
    database_port: int
    database_user: str
    archive_format: str
    acl_verified: bool


def validate_backup_configuration(config: BackupConfiguration) -> None:
    if not config.enabled:
        raise TargetBackupError("backup_disabled")
    if not config.acl_verified:
        raise TargetBackupError("backup_acl_unverified")
    try:
        destination = config.backup_directory.resolve(strict=False)
        repository = config.repository_root.resolve(strict=True)
    except OSError:
        raise TargetBackupError("backup_directory_invalid") from None
    if destination.is_relative_to(repository):
        raise TargetBackupError("backup_directory_invalid")
    if (
        config.database_name != TARGET_DATABASE
        or config.database_host != TARGET_HOST
        or config.database_port != TARGET_HOST_PORT
        or config.archive_format != "custom"
    ):
        raise TargetBackupError("backup_target_invalid")
    if config.database_user != BACKUP_ROLE:
        raise TargetBackupError("backup_role_invalid")


def build_pg_dump_command(
    *, database_name: str, host: str, port: int, username: str
) -> list[str]:
    if (
        database_name != TARGET_DATABASE
        or host not in {"127.0.0.1", "localhost", TARGET_CONTAINER}
        or port not in {5432, TARGET_HOST_PORT}
        or username != BACKUP_ROLE
    ):
        raise TargetBackupError("backup_target_invalid")
    return [
        "pg_dump",
        "--format=custom",
        "--no-owner",
        "--no-acl",
        "--no-password",
        f"--host={host}",
        f"--port={port}",
        f"--username={username}",
        f"--dbname={database_name}",
    ]


def create_archive(
    destination: Path,
    command: list[str],
    *,
    stream_command: Callable[[list[str], Path], int] | None = None,
) -> None:
    streamer = stream_command or _stream_command_to_file
    try:
        status = streamer(command, destination)
    except OSError:
        raise TargetBackupError("backup_dump_failed") from None
    if status != 0:
        raise TargetBackupError("backup_dump_failed")
    if not destination.is_file() or destination.stat().st_size == 0:
        raise TargetBackupError("backup_archive_empty")
    _fsync_file(destination)


def _stream_command_to_file(command: list[str], destination: Path) -> int:
    """Stream binary stdout to disk while keeping diagnostics out of the artifact."""
    with destination.open("xb") as archive, Path(os.devnull).open("wb") as diagnostics:
        process = subprocess.Popen(command, stdout=archive, stderr=diagnostics)
        status = process.wait()
        archive.flush()
        os.fsync(archive.fileno())
    return int(status)


def verify_archive(
    archive_path: Path,
    *,
    list_command: Callable[[Path], bool],
) -> str:
    if not archive_path.is_file() or archive_path.stat().st_size <= 0:
        raise TargetBackupError("backup_archive_empty")
    try:
        valid = list_command(archive_path)
    except Exception:
        valid = False
    if not valid:
        raise TargetBackupError("backup_archive_invalid")
    return sha256_file(archive_path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(
    *,
    backup_id: str,
    created_at: str,
    archive_path: Path,
    archive_checksum: str,
    target_metadata: dict[str, Any],
) -> dict[str, Any]:
    if not target_metadata.get("identity_verified"):
        raise TargetBackupError("backup_target_identity_unverified")
    safe_metadata = {
        key: value for key, value in target_metadata.items() if key in _SAFE_METADATA_KEYS
    }
    manifest = {
        "backup_id": backup_id,
        "created_at_utc": created_at,
        "target": {
            "logical_name": safe_metadata.get("logical_target_name", TARGET_DATABASE),
            "identity_status": "verified",
            "identity_reference": "protected-target-marker-verified",
            "database_name": safe_metadata.get("database_name", TARGET_DATABASE),
            "postgresql_version": safe_metadata.get("postgresql_version"),
        },
        "archive": {
            "format": "postgresql-custom",
            "file": "archive.dump",
            "size_bytes": archive_path.stat().st_size,
            "sha256": archive_checksum,
            "pg_dump_version": safe_metadata.get("pg_dump_version"),
        },
        "inventory": {
            "schema_fingerprint": safe_metadata.get("schema_fingerprint"),
            "row_counts": safe_metadata.get("row_counts", {}),
            "data_fingerprints": safe_metadata.get("data_fingerprints", {}),
            "total_rows": safe_metadata.get("total_rows"),
            "sequence_summary": safe_metadata.get("sequence_summary", {}),
            "extensions": safe_metadata.get("extensions", []),
        },
        "scope": {
            "included_schemas": ["bookstore", "schemapilot_metadata"],
            "backup_role": safe_metadata.get("backup_role", BACKUP_ROLE),
            "backup_privileges": safe_metadata.get("backup_privileges", BACKUP_ROLE_POLICY),
            "excluded": ["object ownership", "ACLs"],
            "limitations": [
                "cluster-global roles, ownership, ACLs, and server configuration are not included"
            ],
        },
        "completion_status": "verified",
        "archive_verification": "pg_restore_list_passed",
    }
    if manifest["target"]["database_name"] != TARGET_DATABASE:
        raise TargetBackupError("backup_target_invalid")
    return manifest


def write_checksum(path: Path, checksum: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise TargetBackupError("backup_checksum_invalid")
    path.write_text(f"{checksum}  archive.dump\n", encoding="ascii", newline="\n")
    _fsync_file(path)


def finalize_backup(staging_directory: Path, manifest: dict[str, Any]) -> Path:
    if manifest.get("completion_status") != "verified":
        raise TargetBackupError("backup_not_verified")
    archive = staging_directory / "archive.dump"
    checksum_file = staging_directory / "archive.sha256"
    if not archive.is_file() or not checksum_file.is_file():
        raise TargetBackupError("backup_not_verified")
    checksum = sha256_file(archive)
    expected_line = f"{checksum}  archive.dump\n"
    try:
        if checksum_file.read_text(encoding="ascii") != expected_line:
            raise TargetBackupError("backup_checksum_mismatch")
    except OSError:
        raise TargetBackupError("backup_not_verified") from None
    if manifest.get("archive", {}).get("sha256") != checksum:
        raise TargetBackupError("backup_checksum_mismatch")
    manifest_path = staging_directory / "manifest.json.tmp"
    with manifest_path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(manifest, stream, sort_keys=True, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    final_manifest = staging_directory / "manifest.json"
    os.replace(manifest_path, final_manifest)
    _fsync_file(final_manifest)
    final_directory = staging_directory.with_name(staging_directory.name.removesuffix(".partial"))
    if final_directory.exists():
        raise TargetBackupError("backup_id_conflict")
    os.replace(staging_directory, final_directory)
    return final_directory


def sanitize_backup_metadata(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: _sanitize_value(item)
        for key, item in value.items()
        if not _SECRET_KEY.search(key)
    }


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return sanitize_backup_metadata(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, str) and re.search(r"postgres(?:ql)?(?:\+\w+)?://[^\s]*@", value, re.I):
        return "[redacted-connection-url]"
    return value


def _fsync_file(path: Path) -> None:
    with path.open("rb+") as stream:
        os.fsync(stream.fileno())


def new_backup_id() -> tuple[str, str]:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{timestamp}-{uuid.uuid4().hex[:12]}", datetime.now(UTC).isoformat()


def verify_backup_directory_acl(path: Path) -> bool:
    """Verify the exact approved four-principal DACL without changing it."""
    if os.name != "nt" or not path.is_dir():
        return False
    try:
        snapshot = _read_windows_acl_snapshot(path)
    except (OSError, ValueError):
        return False
    return validate_backup_acl_snapshot(snapshot)


def _read_windows_acl_snapshot(path: Path) -> dict[str, Any]:
    """Read owner, DACL and current token SID using Windows APIs only."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    get_named_security_info = advapi32.GetNamedSecurityInfoW
    get_named_security_info.argtypes = [
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_named_security_info.restype = wintypes.DWORD
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    status = get_named_security_info(
        str(path), 1, 0x1 | 0x4, ctypes.byref(owner), None,
        ctypes.byref(dacl), None, ctypes.byref(descriptor)
    )
    if status != 0:
        raise OSError(status, "GetNamedSecurityInfoW failed")

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    convert_sid = advapi32.ConvertSidToStringSidW
    convert_sid.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    convert_sid.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
    ]
    advapi32.GetAce.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    advapi32.OpenProcessToken.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    def sid_text(sid: ctypes.c_void_p | int) -> str:
        output = wintypes.LPWSTR()
        sid_value = sid.value if isinstance(sid, ctypes.c_void_p) else sid
        if not convert_sid(ctypes.c_void_p(sid_value), ctypes.byref(output)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(output.value)
        finally:
            local_free(ctypes.cast(output, ctypes.c_void_p))

    try:
        control = wintypes.WORD()
        revision = wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(
            descriptor, ctypes.byref(control), ctypes.byref(revision)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        dacl_present = wintypes.BOOL()
        dacl_defaulted = wintypes.BOOL()
        checked_dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(
            descriptor,
            ctypes.byref(dacl_present),
            ctypes.byref(checked_dacl),
            ctypes.byref(dacl_defaulted),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not dacl_present.value or not checked_dacl.value:
            raise ValueError("DACL is absent")

        class AclSizeInformation(ctypes.Structure):
            _fields_ = [
                ("AceCount", wintypes.DWORD),
                ("AclBytesInUse", wintypes.DWORD),
                ("AclBytesFree", wintypes.DWORD),
            ]

        size_information = AclSizeInformation()
        if not advapi32.GetAclInformation(
            checked_dacl,
            ctypes.byref(size_information),
            ctypes.sizeof(size_information),
            2,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        rules: list[dict[str, Any]] = []
        for index in range(size_information.AceCount):
            ace_pointer = ctypes.c_void_p()
            if not advapi32.GetAce(checked_dacl, index, ctypes.byref(ace_pointer)):
                raise ctypes.WinError(ctypes.get_last_error())
            ace_type, ace_flags, _ace_size, mask = struct.unpack(
                "<BBHI", ctypes.string_at(ace_pointer, 8)
            )
            ace_address = int(ace_pointer.value)
            sid = sid_text(ace_address + 8)
            inheritance = (1 if ace_flags & 0x1 else 0) | (2 if ace_flags & 0x2 else 0)
            propagation = (1 if ace_flags & 0x4 else 0) | (2 if ace_flags & 0x8 else 0)
            rules.append(
                {
                    "sid": sid,
                    "rights": mask,
                    "allow": ace_type == 0,
                    "inherited": bool(ace_flags & 0x10),
                    "inheritance": inheritance,
                    "propagation": propagation,
                }
            )

        class SidAndAttributes(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        class TokenUser(ctypes.Structure):
            _fields_ = [("User", SidAndAttributes)]

        token = ctypes.c_void_p()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            required = wintypes.DWORD()
            advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(required))
            buffer = ctypes.create_string_buffer(required.value)
            if not advapi32.GetTokenInformation(
                token, 1, buffer, required.value, ctypes.byref(required)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            current_sid = sid_text(ctypes.cast(buffer, ctypes.POINTER(TokenUser)).contents.User.Sid)
        finally:
            kernel32.CloseHandle(token)
        return {
            "owner_sid": sid_text(owner),
            "dacl_protected": bool(control.value & 0x1000),
            "current_sid": current_sid,
            "rules": rules,
        }
    finally:
        local_free(descriptor)


_BACKUP_ACL_POLICY = {
    "S-1-5-21-3075835803-2868085356-949822017-1001": 2_032_127,  # Full Control
    "S-1-5-21-3075835803-2868085356-949822017-1003": 197_055,  # Modify
    "S-1-5-18": 2_032_127,  # SYSTEM: Full Control
    "S-1-5-32-544": 2_032_127,  # Administrators: Full Control
}
_BACKUP_ACL_OWNER_SID = "S-1-5-21-3075835803-2868085356-949822017-1001"
_BACKUP_ACL_CURRENT_SID = "S-1-5-21-3075835803-2868085356-949822017-1003"
_BACKUP_ACL_MODIFY_SYNCHRONIZE = 1_048_576
_BACKUP_ACL_INHERIT_BOTH = 3


def validate_backup_acl_snapshot(snapshot: dict[str, Any]) -> bool:
    """Validate SIDs and explicit ACL fields returned by the read-only Windows probe."""
    if (
        snapshot.get("owner_sid") != _BACKUP_ACL_OWNER_SID
        or snapshot.get("dacl_protected") is not True
    ):
        return False
    rules = snapshot.get("rules")
    if not isinstance(rules, list) or len(rules) != len(_BACKUP_ACL_POLICY):
        return False
    by_sid: dict[str, dict[str, Any]] = {}
    for rule in rules:
        if not isinstance(rule, dict):
            return False
        sid = rule.get("sid")
        if not isinstance(sid, str) or sid not in _BACKUP_ACL_POLICY or sid in by_sid:
            return False
        if (
            rule.get("allow") is not True
            or rule.get("inherited") is not False
            or rule.get("inheritance") != _BACKUP_ACL_INHERIT_BOTH
            or rule.get("propagation") != 0
        ):
            return False
        expected_rights = _BACKUP_ACL_POLICY[sid]
        actual_rights = rule.get("rights")
        if sid == _BACKUP_ACL_CURRENT_SID:
            # FileSystemAccessRule reports Synchronize alongside Modify on Windows.
            if actual_rights != expected_rights and actual_rights != (
                expected_rights | _BACKUP_ACL_MODIFY_SYNCHRONIZE
            ):
                return False
        elif actual_rights != expected_rights:
            return False
        by_sid[sid] = rule
    if set(by_sid) != set(_BACKUP_ACL_POLICY):
        return False
    current_sid = snapshot.get("current_sid")
    return (
        current_sid in _BACKUP_ACL_POLICY
        and by_sid[current_sid]["rights"] in {
            _BACKUP_ACL_POLICY[current_sid],
            _BACKUP_ACL_POLICY[current_sid] | _BACKUP_ACL_MODIFY_SYNCHRONIZE,
        }
    )


def preflight_backup_directory(path: Path, *, repository_root: Path) -> None:
    """Verify the existing directory and current access using a removable probe only."""
    if not path.is_dir():
        raise TargetBackupError("backup_directory_missing")
    try:
        resolved_path = path.resolve(strict=True)
        resolved_path.relative_to(repository_root.resolve(strict=True))
    except ValueError:
        pass
    except OSError:
        raise TargetBackupError("backup_directory_invalid") from None
    else:
        raise TargetBackupError("backup_directory_invalid")
    if not verify_backup_directory_acl(resolved_path):
        raise TargetBackupError("backup_acl_unverified")
    probe_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".schemapilot-backup-preflight-", dir=resolved_path, delete=False
        ) as probe:
            probe_path = Path(probe.name)
            probe.write(b"SchemaPilot backup directory access probe")
            probe.flush()
            os.fsync(probe.fileno())
        if probe_path.read_bytes() != b"SchemaPilot backup directory access probe":
            raise TargetBackupError("backup_directory_unwritable")
    except OSError:
        raise TargetBackupError("backup_directory_unwritable") from None
    finally:
        if probe_path is not None:
            try:
                probe_path.unlink(missing_ok=True)
            except OSError:
                raise TargetBackupError("backup_directory_probe_cleanup_failed") from None


def _docker(
    args: list[str], *, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["docker", *args],
            input=input_bytes,
            capture_output=True,
            check=False,
        )
    except OSError:
        raise TargetBackupError("docker_unavailable") from None


def _target_script(script: str, *, input_bytes: bytes | None = None) -> bytes:
    helper_id, helper_name = _create_target_helper()
    try:
        started = _docker(["start", helper_id])
        if started.returncode != 0:
            raise TargetBackupError("target_backup_helper_failed")
        result = _docker(
            ["exec", "-i", helper_id, "/bin/sh", "-c", script],
            input_bytes=input_bytes,
        )
        if result.returncode != 0:
            raise TargetBackupError("target_backup_operation_failed")
        return result.stdout
    finally:
        _remove_exact_container(helper_id, helper_name)


def _create_target_helper() -> tuple[str, str]:
    """Create an isolated PostgreSQL client with secrets read-only and tempfs scratch."""
    name = f"schemapilot-target-backup-helper-{uuid.uuid4().hex[:12]}"
    before = _docker(["volume", "ls", "-q"])
    if before.returncode != 0:
        raise TargetBackupError("docker_unavailable")
    created = _docker(
        [
            "create", "--name", name,
            "--network", TARGET_NETWORK,
            "--user", "70:70",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--tmpfs", "/var/lib/postgresql/data:rw,noexec,nosuid,size=16m",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=8m",
            "--mount",
            "type=volume,source=schemapilot_target_secrets,target=/run/phase8b-secrets,readonly",
            "--entrypoint", "/bin/sh", "postgres:16-alpine", "-c", "sleep 3600",
        ]
    )
    if created.returncode != 0:
        raise TargetBackupError("target_backup_helper_failed")
    container_id = created.stdout.decode("ascii", "ignore").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise TargetBackupError("target_backup_helper_failed")
    inspected = _docker(["inspect", container_id])
    after = _docker(["volume", "ls", "-q"])
    try:
        details = json.loads(inspected.stdout)[0]
        mounts = details["Mounts"]
        tmpfs = details["HostConfig"]["Tmpfs"]
        port_bindings = details["HostConfig"].get("PortBindings") or {}
        isolation_ok = (
            inspected.returncode == 0
            and after.returncode == 0
            and len(mounts) == 1
            and mounts[0].get("Type") == "volume"
            and mounts[0].get("Name") == "schemapilot_target_secrets"
            and mounts[0].get("Destination") == "/run/phase8b-secrets"
            and mounts[0].get("RW") is False
            and set(tmpfs) == {"/tmp", "/var/lib/postgresql/data"}
            and details["HostConfig"].get("NetworkMode") == TARGET_NETWORK
            and not any(value for value in port_bindings.values())
            and details["Config"].get("User") == "70:70"
            and details["Config"].get("Image") == "postgres:16-alpine"
            and details["HostConfig"].get("ReadonlyRootfs") is True
            and "ALL" in details["HostConfig"].get("CapDrop", [])
            and "no-new-privileges" in details["HostConfig"].get("SecurityOpt", [])
            and not (
                set(after.stdout.decode().splitlines())
                - set(before.stdout.decode().splitlines())
            )
        )
        if not isolation_ok:
            raise TargetBackupError("target_backup_helper_isolation_failed")
    except (IndexError, KeyError, TypeError, json.JSONDecodeError):
        _remove_exact_container(container_id, name)
        raise TargetBackupError("target_backup_helper_isolation_failed") from None
    except TargetBackupError:
        _remove_exact_container(container_id, name)
        raise
    return container_id, name


_VERIFY_TARGET_IDENTITY = r'''
set -eu
umask 077
password=$(tr -d '\r\n' < /run/phase8b-secrets/target_inspector_password)
expected=$(tr -d '\r\n' < /run/phase8b-secrets/target_instance_uuid)
uuid_pattern='^[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$'
printf '%s' "$expected" | grep -Eq "$uuid_pattern" || exit 1
pgpass=$(mktemp /tmp/schemapilot-pgpass.XXXXXX)
trap 'rm -f "$pgpass"; unset password expected' EXIT HUP INT TERM
printf 'schemapilot-target-db:5432:schemapilot_target:schemapilot_target_inspector:%s\n' \
  "$password" > "$pgpass"
unset password
chmod 0600 "$pgpass"
export PGPASSFILE="$pgpass" PGOPTIONS='-c default_transaction_read_only=on'
info_query="SELECT current_database(), current_user, current_setting('server_version_num'), "
info_query="$info_query current_setting('transaction_read_only')"
info=$(psql -X -A -t -F '|' -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_inspector -d schemapilot_target -v ON_ERROR_STOP=1 \
  -c "$info_query")
[ "$info" = 'schemapilot_target|schemapilot_target_inspector|160015|on' ] || exit 2
count=$(psql -X -A -t -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_inspector -d schemapilot_target -v ON_ERROR_STOP=1 \
  -c 'SELECT count(*) FROM schemapilot_metadata.target_instance')
large_objects=$(psql -X -A -t -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_inspector -d schemapilot_target -v ON_ERROR_STOP=1 \
  -c 'SELECT count(*) FROM pg_largeobject_metadata')
[ "$large_objects" = 0 ] || exit 4
identity_query="SELECT coalesce(bool_and(installation_uuid::text = '$expected' "
identity_query="$identity_query AND logical_target_name='schemapilot_target'), false) "
identity_query="$identity_query FROM schemapilot_metadata.target_instance"
match=$(printf '%s\n' "$identity_query" |
  psql -X -A -t -h schemapilot-target-db -p 5432 \
    -U schemapilot_target_inspector -d schemapilot_target -v ON_ERROR_STOP=1 -f -)
[ "$count" = 1 ] && [ "$match" = t ] || exit 3
unset identity_query uuid_pattern info_query
printf 'identity_verified\n'
'''


def _verify_target_identity() -> None:
    result = _target_script(_VERIFY_TARGET_IDENTITY).decode("ascii", "ignore").strip()
    if result != "identity_verified":
        raise TargetBackupError("backup_target_identity_unverified")


_ROLE_EXISTS = r'''
set -eu
secret=/run/phase8b-secrets/target_bootstrap_password
pgpass=$(mktemp /tmp/schemapilot-pgpass.XXXXXX)
trap 'rm -f "$pgpass"' EXIT HUP INT TERM
umask 077
password=$(tr -d '\r\n' < "$secret")
printf 'schemapilot-target-db:5432:schemapilot_target:schemapilot_target_bootstrap:%s\n' \
  "$password" > "$pgpass"
unset password
PGPASSFILE="$pgpass" psql -X -A -t -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_bootstrap -d schemapilot_target \
  -c "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='schemapilot_target_backup')"
'''

_CREATE_BACKUP_ROLE = r'''
set -eu
umask 077
bootstrap=$(tr -d '\r\n' < /run/phase8b-secrets/target_bootstrap_password)
backup=$(tr -d '\r\n' < /run/phase8b-secrets/target_backup_password)
bootstrap_file=$(mktemp /tmp/schemapilot-pgpass.XXXXXX)
trap 'rm -f "$bootstrap_file"; unset bootstrap backup' EXIT HUP INT TERM
printf 'schemapilot-target-db:5432:schemapilot_target:schemapilot_target_bootstrap:%s\n' \
  "$bootstrap" > "$bootstrap_file"
unset bootstrap
chmod 0600 "$bootstrap_file"
{
  printf '%s\n' 'BEGIN;'
  printf '%s%s%s\n' \
    'CREATE ROLE schemapilot_target_backup LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE ' \
    'NOREPLICATION NOBYPASSRLS NOINHERIT CONNECTION LIMIT 2 PASSWORD ' \
    "'$backup';"
  printf '%s\n' \
    'GRANT CONNECT ON DATABASE schemapilot_target TO schemapilot_target_backup;' \
    'GRANT USAGE ON SCHEMA bookstore, schemapilot_metadata TO schemapilot_target_backup;' \
    'GRANT SELECT ON ALL TABLES IN SCHEMA bookstore, schemapilot_metadata ' \
    'TO schemapilot_target_backup;' \
    'GRANT SELECT ON ALL SEQUENCES IN SCHEMA bookstore TO schemapilot_target_backup;' \
    'COMMIT;'
} | PGPASSFILE="$bootstrap_file" psql -X --set=ON_ERROR_STOP=1 -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_bootstrap -d schemapilot_target >/dev/null
unset backup
'''

_VERIFY_BACKUP_ROLE = r'''
set -eu
umask 077
password=$(tr -d '\r\n' < /run/phase8b-secrets/target_backup_password)
pgpass=$(mktemp /tmp/schemapilot-pgpass.XXXXXX)
trap 'rm -f "$pgpass"; unset password' EXIT HUP INT TERM
printf 'schemapilot-target-db:5432:schemapilot_target:schemapilot_target_backup:%s\n' \
  "$password" > "$pgpass"
unset password
chmod 0600 "$pgpass"
PGPASSFILE="$pgpass" psql -X -A -t -F '|' -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_backup -d schemapilot_target -c "
SELECT current_database(), current_user, current_setting('server_version'),
       has_database_privilege(current_user,current_database(),'CONNECT'),
       has_schema_privilege(current_user,'bookstore','USAGE'),
       has_schema_privilege(current_user,'schemapilot_metadata','USAGE'),
       NOT has_schema_privilege(current_user,'bookstore','CREATE'),
       NOT has_schema_privilege(current_user,'schemapilot_metadata','CREATE'),
       r.rolsuper, r.rolcreatedb, r.rolcreaterole, r.rolbypassrls,
       NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.nspname IN ('bookstore','schemapilot_metadata')
                     AND c.relkind IN ('r','p','v','m','S')
                     AND (c.relowner=r.oid OR (c.relkind <> 'S' AND
                          (NOT has_table_privilege(current_user,c.oid,'SELECT')
                          OR has_table_privilege(current_user,c.oid,'INSERT')
                          OR has_table_privilege(current_user,c.oid,'UPDATE')
                          OR has_table_privilege(current_user,c.oid,'DELETE')
                          OR has_table_privilege(current_user,c.oid,'TRUNCATE'))))),
       NOT EXISTS (SELECT 1 FROM pg_class s JOIN pg_namespace n ON n.oid=s.relnamespace
                   WHERE n.nspname='bookstore' AND s.relkind='S'
                     AND NOT has_sequence_privilege(current_user,s.oid,'SELECT')),
       NOT EXISTS (SELECT 1 FROM pg_database d
                   WHERE d.datname=current_database() AND d.datdba=r.oid),
       NOT EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid)
FROM pg_roles r WHERE r.rolname=current_user"
'''

_TARGET_METADATA = r'''
set -eu
umask 077
password=$(tr -d '\r\n' < /run/phase8b-secrets/target_backup_password)
expected=$(tr -d '\r\n' < /run/phase8b-secrets/target_instance_uuid)
pgpass=$(mktemp /tmp/schemapilot-pgpass.XXXXXX)
trap 'rm -f "$pgpass"; unset password expected' EXIT HUP INT TERM
printf 'schemapilot-target-db:5432:schemapilot_target:schemapilot_target_backup:%s\n' \
  "$password" > "$pgpass"
unset password
chmod 0600 "$pgpass"
identity_count=$(PGOPTIONS='-c default_transaction_read_only=on' \
  PGPASSFILE="$pgpass" psql -X -A -t -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_backup -d schemapilot_target -v ON_ERROR_STOP=1 \
  -c "SELECT count(*) FROM schemapilot_metadata.target_instance")
identity_sql="SELECT coalesce(bool_and(installation_uuid::text = '$expected'"
identity_sql="$identity_sql AND logical_target_name='schemapilot_target'),false)"
identity_sql="$identity_sql FROM schemapilot_metadata.target_instance;"
identity_match=$(printf '%s\n' "$identity_sql" |
  PGOPTIONS='-c default_transaction_read_only=on' PGPASSFILE="$pgpass" \
    psql -X -A -t -h schemapilot-target-db -p 5432 \
    -U schemapilot_target_backup -d schemapilot_target -v ON_ERROR_STOP=1 -f -)
[ "$identity_count" = 1 ] && [ "$identity_match" = t ] || exit 1
unset expected identity_match identity_count identity_sql
PGOPTIONS='-c default_transaction_read_only=on' PGPASSFILE="$pgpass" \
  psql -X -A -t -h schemapilot-target-db -p 5432 \
  -U schemapilot_target_backup -d schemapilot_target -v ON_ERROR_STOP=1 <<'SQL'
WITH identity AS (
 SELECT count(*) AS marker_count,
        bool_and(logical_target_name='schemapilot_target') AS marker_name_match
 FROM schemapilot_metadata.target_instance
), table_rows AS (
 SELECT c.relname AS table_name,
        (xpath('/row/n/text()', query_to_xml(
            format('SELECT count(*) AS n FROM %I.%I', n.nspname, c.relname),
            false, true, ''))
        )[1]::text::bigint AS row_count,
        (xpath('/row/fingerprint/text()', query_to_xml(
            format(
                'SELECT md5(coalesce(string_agg(to_jsonb(t)::text, chr(10) '
                'ORDER BY to_jsonb(t)::text), %L)) AS fingerprint FROM %I.%I t',
                '', n.nspname, c.relname),
            false, true, ''))
        )[1]::text AS data_fingerprint
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='bookstore' AND c.relkind IN ('r','p')
), sequences AS (
 SELECT jsonb_agg(jsonb_build_object(
          'name',s.sequencename,'last_value',s.last_value,
          'start_value',s.start_value,'min_value',s.min_value,
          'max_value',s.max_value,'increment_by',s.increment_by,
          'cycle',s.cycle) ORDER BY s.sequencename) AS state,
        count(*) AS sequence_count
 FROM pg_sequences s WHERE s.schemaname='bookstore'
), schema_objects AS (
 SELECT jsonb_agg(jsonb_build_object(
          'schema',n.nspname,'name',c.relname,'kind',c.relkind,
          'columns',(SELECT jsonb_agg(jsonb_build_object(
              'name',a.attname,'type',format_type(a.atttypid,a.atttypmod),
              'not_null',a.attnotnull,'default',pg_get_expr(d.adbin,d.adrelid))
              ORDER BY a.attnum)
            FROM pg_attribute a LEFT JOIN pg_attrdef d
              ON d.adrelid=a.attrelid AND d.adnum=a.attnum
            WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped),
          'view_definition',CASE WHEN c.relkind IN ('v','m')
            THEN pg_get_viewdef(c.oid,true) ELSE NULL END,
          'triggers',(SELECT jsonb_agg(pg_get_triggerdef(t.oid,true) ORDER BY t.tgname)
            FROM pg_trigger t WHERE t.tgrelid=c.oid AND NOT t.tgisinternal),
          'constraints',(SELECT jsonb_agg(pg_get_constraintdef(con.oid,true)
              ORDER BY con.conname)
            FROM pg_constraint con WHERE con.conrelid=c.oid),
          'indexes',(SELECT jsonb_agg(pg_get_indexdef(ix.indexrelid)
              ORDER BY ic.relname)
            FROM pg_index ix JOIN pg_class ic ON ic.oid=ix.indexrelid
            WHERE ix.indrelid=c.oid)) ORDER BY n.nspname,c.relname,c.relkind) AS objects
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname IN ('bookstore','schemapilot_metadata')
   AND c.relkind IN ('r','p','v','m','S','f')
), extension_list AS (
 SELECT jsonb_agg(extname ORDER BY extname) AS names FROM pg_extension
), routine_inventory AS (
 SELECT count(*) AS routine_count,
        md5(coalesce(string_agg(pg_get_functiondef(p.oid),chr(10)
            ORDER BY n.nspname,p.proname,p.oid),'')) AS definition_fingerprint
 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname IN ('bookstore','schemapilot_metadata')
)
SELECT jsonb_build_object(
 'database_name',current_database(), 'role_name',current_user,
 'server_version',current_setting('server_version'),
 'version_num',current_setting('server_version_num'),
 'identity_marker_count',identity.marker_count,
 'identity_match',identity.marker_name_match,
 'row_counts',(SELECT jsonb_object_agg(table_name,row_count ORDER BY table_name) FROM table_rows),
 'data_fingerprints',(SELECT jsonb_object_agg(
     table_name,data_fingerprint ORDER BY table_name) FROM table_rows),
 'total_rows',(SELECT sum(row_count) FROM table_rows),
 'sequence_summary',jsonb_build_object('count',sequences.sequence_count,
                                      'state',sequences.state),
 'extensions',extension_list.names,
 'routine_count',routine_inventory.routine_count,
 'routine_fingerprint',routine_inventory.definition_fingerprint,
 'schema_fingerprint',md5(coalesce(schema_objects.objects::text,'')),
 'objects',schema_objects.objects
)
FROM identity,schema_objects,extension_list,sequences,routine_inventory;
SQL
'''


def _target_metadata() -> dict[str, Any]:
    raw = _target_script(_TARGET_METADATA).decode("utf-8").strip()
    try:
        metadata = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError):
        raise TargetBackupError("backup_target_metadata_unavailable") from None
    if (
        metadata.get("database_name") != TARGET_DATABASE
        or metadata.get("role_name") != BACKUP_ROLE
        or not str(metadata.get("version_num", "")).startswith("16")
        or metadata.get("identity_marker_count") != 1
        or not metadata.get("identity_match")
    ):
        raise TargetBackupError("backup_target_identity_unverified")
    schema_bytes = json.dumps(
        {
            "relations": metadata.get("objects"),
            "routine_fingerprint": metadata.get("routine_fingerprint"),
            "routine_count": metadata.get("routine_count"),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    metadata["schema_fingerprint"] = hashlib.sha256(schema_bytes).hexdigest()
    return metadata


def _ensure_backup_role() -> None:
    role_exists = _target_script(_ROLE_EXISTS).decode("ascii").strip()
    if role_exists not in {"t", "f"}:
        raise TargetBackupError("backup_role_verification_failed")
    if role_exists == "f":
        if _secret_file_exists("target_backup_password"):
            _verify_existing_backup_secret()
        else:
            password = _generate_backup_password()
            _store_backup_password(password)
        try:
            _target_script(_CREATE_BACKUP_ROLE)
        except TargetBackupError:
            raise
    elif not _secret_file_exists("target_backup_password"):
        raise TargetBackupError("backup_secret_missing")
    result = _target_script(_VERIFY_BACKUP_ROLE).decode("ascii").strip().split("|")
    if len(result) != 16 or result[0] != TARGET_DATABASE or result[1] != BACKUP_ROLE:
        raise TargetBackupError("backup_role_verification_failed")
    if (
        result[3:8] != ["t"] * 5
        or result[8:12] != ["f"] * 4
        or result[12:16] != ["t"] * 4
    ):
        raise TargetBackupError("backup_role_privileges_rejected")


def _verify_existing_backup_secret() -> None:
    """Validate an interrupted credential transfer without reading it onto the host."""
    helper_id, helper_name = _create_secret_helper(read_only=True, user="70:70")
    try:
        started = _docker(["start", helper_id])
        if started.returncode != 0:
            raise TargetBackupError("backup_secret_verification_failed")
        command = (
            "set -eu; test \"$(id -u):$(id -g)\" = 70:70; "
            "file=/run/phase8b-secrets/target_backup_password; "
            "test -f \"$file\" && test -r \"$file\" && test -s \"$file\"; "
            "test \"$(stat -c '%u:%g:%a:%s' \"$file\")\" = 70:70:400:64; "
            "LC_ALL=C grep -Eq '^[A-Za-z0-9_+=/-]{64}$' \"$file\""
        )
        result = _docker(["exec", helper_id, "/bin/sh", "-c", command])
        if result.returncode != 0:
            raise TargetBackupError("backup_secret_verification_failed")
    finally:
        _remove_exact_container(helper_id, helper_name)


def _generate_backup_password() -> bytes:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789_+=/-"
    return "".join(secrets.choice(alphabet) for _ in range(64)).encode("ascii")


def _secret_file_exists(filename: str) -> bool:
    if filename != "target_backup_password":
        raise TargetBackupError("backup_secret_invalid")
    try:
        output = _target_script(
            f"test -f /run/phase8b-secrets/{filename} && printf present"
        )
    except TargetBackupError:
        return False
    return output.decode("ascii", "ignore").strip() == "present"


def _store_backup_password(password: bytes) -> None:
    helper_id, helper_name = _create_secret_helper(read_only=False, user="0:0")
    try:
        result = _docker(["start", helper_id])
        if result.returncode != 0:
            raise TargetBackupError("backup_secret_staging_failed")
        write_command = (
            "set -eu; umask 077; "
            "dd of=/run/phase8b-secrets/target_backup_password 2>/dev/null; "
            "chown 70:70 /run/phase8b-secrets/target_backup_password; "
            "chmod 0400 /run/phase8b-secrets/target_backup_password; "
            "test -f /run/phase8b-secrets/target_backup_password; "
            "test -s /run/phase8b-secrets/target_backup_password; "
            "test \"$(wc -c < /run/phase8b-secrets/target_backup_password)\" -eq 64"
        )
        write_result = _docker(
            ["exec", "-i", helper_id, "/bin/sh", "-c", write_command],
            input_bytes=password,
        )
        if write_result.returncode != 0:
            raise TargetBackupError("backup_secret_staging_failed")
    finally:
        _remove_exact_container(helper_id, helper_name)
    _verify_secret_password(password)


def _verify_secret_password(password: bytes) -> None:
    helper_id, helper_name = _create_secret_helper(read_only=True, user="70:70")
    try:
        result = _docker(["start", helper_id])
        if result.returncode != 0:
            raise TargetBackupError("backup_secret_verification_failed")
        verify_command = (
            "set -eu; test \"$(id -u):$(id -g)\" = 70:70; "
            "file=/run/phase8b-secrets/target_backup_password; "
            "test -f \"$file\"; test -r \"$file\"; test -s \"$file\"; "
            "test \"$(stat -c '%u:%g:%a:%s' \"$file\")\" = 70:70:400:64; "
            "cmp - \"$file\""
        )
        verified = _docker(
            ["exec", "-i", helper_id, "/bin/sh", "-c", verify_command],
            input_bytes=password,
        )
        if verified.returncode != 0:
            raise TargetBackupError("backup_secret_verification_failed")
    finally:
        _remove_exact_container(helper_id, helper_name)


def _create_secret_helper(*, read_only: bool, user: str) -> tuple[str, str]:
    name = f"schemapilot-backup-secret-{uuid.uuid4().hex[:12]}"
    volume_before = _docker(["volume", "ls", "-q"])
    if volume_before.returncode != 0:
        raise TargetBackupError("docker_unavailable")
    create = [
        "create",
        "--name",
        name,
        "--network",
        "none",
        "--user",
        user,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/var/lib/postgresql/data:rw,noexec,nosuid,size=16m",
        "--mount",
        (
            "type=volume,source=schemapilot_target_secrets,target=/run/phase8b-secrets"
            f"{',readonly' if read_only else ''}"
        ),
    ]
    if read_only:
        create.extend(["--read-only"])
    else:
        create.extend(["--read-only", "--cap-add", "CHOWN", "--cap-add", "FOWNER"])
    create.extend(
        ["--entrypoint", "/bin/sh", "postgres:16-alpine", "-c", "sleep 3600"]
    )
    created = _docker(create)
    if created.returncode != 0:
        raise TargetBackupError("backup_secret_helper_failed")
    container_id = created.stdout.decode("ascii", "ignore").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise TargetBackupError("backup_secret_helper_failed")
    inspect = _docker(["inspect", container_id])
    volume_after = _docker(["volume", "ls", "-q"])
    try:
        details = json.loads(inspect.stdout)[0]
        mounts = details["Mounts"]
        tmpfs = details["HostConfig"]["Tmpfs"]
        port_bindings = details["HostConfig"].get("PortBindings") or {}
        # Docker inspect normalizes Linux capabilities with the CAP_ prefix.
        expected_cap_add = {"CAP_CHOWN", "CAP_FOWNER"} if not read_only else set()
        valid_mounts = (
            len(mounts) == 1
            and mounts[0].get("Type") == "volume"
            and mounts[0].get("Name") == "schemapilot_target_secrets"
            and mounts[0].get("Destination") == "/run/phase8b-secrets"
            and bool(mounts[0].get("RW")) is (not read_only)
            and set(tmpfs) == {"/var/lib/postgresql/data"}
            and details["HostConfig"].get("NetworkMode") == "none"
            and not any(value for value in port_bindings.values())
            and details["Config"].get("User") == user
            and details["Config"].get("Image") == "postgres:16-alpine"
            and details["HostConfig"].get("ReadonlyRootfs") is True
            and details["HostConfig"].get("CapDrop") == ["ALL"]
            and set(details["HostConfig"].get("CapAdd") or []) == expected_cap_add
            and "no-new-privileges" in details["HostConfig"].get("SecurityOpt", [])
        )
        unexpected = set(volume_after.stdout.decode().splitlines()) - set(
            volume_before.stdout.decode().splitlines()
        )
        if not valid_mounts or unexpected:
            _remove_exact_container(container_id, name)
            raise TargetBackupError("backup_secret_helper_isolation_failed")
    except (IndexError, KeyError, TypeError, json.JSONDecodeError):
        _remove_exact_container(container_id, name)
        raise TargetBackupError("backup_secret_helper_isolation_failed") from None
    return container_id, name


def _remove_exact_container(container_id: str, name: str) -> None:
    inspected = _docker(["inspect", "--format", "{{.Id}}|{{.Name}}", container_id])
    if inspected.returncode == 0:
        identity = inspected.stdout.decode("ascii", "ignore").strip()
        if identity == f"{container_id}|/{name}":
            _docker(["rm", "-f", container_id])


def _run_dump(destination: Path) -> None:
    dump = build_pg_dump_command(
        database_name=TARGET_DATABASE,
        host=TARGET_CONTAINER,
        port=5432,
        username=BACKUP_ROLE,
    )
    shell = r'''
set -eu
umask 077
password=$(tr -d '\r\n' < /run/phase8b-secrets/target_backup_password)
pgpass=$(mktemp /tmp/schemapilot-pgpass.XXXXXX)
trap 'rm -f "$pgpass"; unset password' EXIT HUP INT TERM
printf 'schemapilot-target-db:5432:schemapilot_target:schemapilot_target_backup:%%s\n' \
  "$password" > "$pgpass"
unset password
chmod 0600 "$pgpass"
export PGPASSFILE="$pgpass"
exec %s
'''
    import shlex

    shell = shell % shlex.join(dump)
    helper_id, helper_name = _create_target_helper()
    try:
        started = _docker(["start", helper_id])
        if started.returncode != 0:
            raise TargetBackupError("backup_dump_failed")
        create_archive(
            destination,
            ["docker", "exec", helper_id, "/bin/sh", "-c", shell],
        )
    finally:
        _remove_exact_container(helper_id, helper_name)


def _verify_archive_listing(archive: Path) -> bool:
    helper_id: str | None = None
    helper_name: str | None = None
    try:
        helper_id, helper_name = _create_target_helper()
        started = _docker(["start", helper_id])
        if started.returncode != 0:
            return False
        with archive.open("rb") as source:
            process = subprocess.run(
                ["docker", "exec", "-i", helper_id, "pg_restore", "--list"],
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    except OSError:
        return False
    except TargetBackupError:
        return False
    finally:
        if helper_id is not None and helper_name is not None:
            _remove_exact_container(helper_id, helper_name)
    return (
        process.returncode == 0
        and b"SCHEMA - bookstore" in process.stdout
        and b"SCHEMA - schemapilot_metadata" in process.stdout
        and b"TABLE DATA" in process.stdout
        and b"target_instance" in process.stdout
    )


def run_backup(
    config: BackupConfiguration,
    *,
    repository_root: Path,
    target_container_id: str,
) -> Path:
    validate_backup_configuration(config)
    if target_container_id != "761b30e25a4c4044a2732f2a8795c0f5fa6e62d103418a0ef8ff459399013668":
        raise TargetBackupError("backup_target_identity_unverified")
    identity = _docker(
        [
            "inspect",
            TARGET_CONTAINER,
            "--format",
            "{{.Id}}|{{.State.Status}}|{{.State.Health.Status}}",
        ]
    )
    expected_status = f"{target_container_id}|running|healthy"
    if (
        identity.returncode != 0
        or identity.stdout.decode("ascii", "ignore").strip() != expected_status
    ):
        raise TargetBackupError("backup_target_unavailable")

    _verify_target_identity()

    backup_id, created_at = new_backup_id()
    staging = config.backup_directory / f"{backup_id}.partial"
    staging.mkdir(mode=0o700)
    try:
        _ensure_backup_role()
        before = _target_metadata()
        pg_dump_version = _pg_dump_version()
        _run_dump(staging / "archive.dump")
        checksum = verify_archive(staging / "archive.dump", list_command=_verify_archive_listing)
        write_checksum(staging / "archive.sha256", checksum)
        after = _target_metadata()
        _verify_target_identity()
        comparable = (
            "schema_fingerprint",
            "row_counts",
            "data_fingerprints",
            "total_rows",
            "sequence_summary",
            "objects",
            "extensions",
        )
        if any(before.get(key) != after.get(key) for key in comparable):
            raise TargetBackupError("backup_target_changed_during_dump")
        metadata = {
            "logical_target_name": "schemapilot_target",
            "database_name": after["database_name"],
            "postgresql_version": after["server_version"],
            "pg_dump_version": pg_dump_version,
            "schema_fingerprint": after["schema_fingerprint"],
            "row_counts": after["row_counts"],
            "data_fingerprints": after["data_fingerprints"],
            "total_rows": after["total_rows"],
            "sequence_summary": after["sequence_summary"],
            "extensions": after["extensions"],
            "identity_verified": True,
            "backup_role": BACKUP_ROLE,
            "backup_privileges": BACKUP_ROLE_POLICY,
        }
        manifest = build_manifest(
            backup_id=backup_id,
            created_at=created_at,
            archive_path=staging / "archive.dump",
            archive_checksum=checksum,
            target_metadata=metadata,
        )
        return finalize_backup(staging, manifest)
    except Exception:
        # Preserve incomplete evidence under the explicit .partial name.
        raise


def _pg_dump_version() -> str:
    version = _target_script("pg_dump --version").decode("ascii", "ignore").strip()
    if "PostgreSQL) 16." not in version:
        raise TargetBackupError("backup_tool_version_rejected")
    return version


def _target_id_is_expected() -> str:
    result = _docker(["inspect", TARGET_CONTAINER, "--format", "{{.Id}}"])
    if result.returncode != 0:
        raise TargetBackupError("backup_target_unavailable")
    target_id = result.stdout.decode("ascii", "ignore").strip()
    if target_id != "761b30e25a4c4044a2732f2a8795c0f5fa6e62d103418a0ef8ff459399013668":
        raise TargetBackupError("backup_target_identity_unverified")
    return target_id


def _backup_configuration_from_environment(repository_root: Path) -> BackupConfiguration:
    if os.environ.get("SCHEMAPILOT_TARGET_BACKUP_ENABLED", "").strip().casefold() != "true":
        raise TargetBackupError("backup_disabled")
    if not os.environ.get("LOCALAPPDATA"):
        raise TargetBackupError("backup_directory_invalid")
    settings = get_settings()
    if (
        not settings.target_inspection_enabled
        or settings.target_execution_enabled
        or settings.allow_app_migrations
    ):
        raise TargetBackupError("backup_target_invalid")
    try:
        url = make_url((settings.target_database_url or "").strip())
    except Exception:
        raise TargetBackupError("backup_target_invalid") from None
    if (
        url.drivername != "postgresql+psycopg"
        or url.password is not None
        or url.username != "schemapilot_target_inspector"
        or url.host != TARGET_HOST
        or url.port != TARGET_HOST_PORT
        or url.database != TARGET_DATABASE
        or bool(url.query)
    ):
        raise TargetBackupError("backup_target_invalid")
    for field_name in ("app_database_url", "demo_database_url", "sandbox_database_url"):
        protected = (getattr(settings, field_name) or "").strip()
        if not protected:
            continue
        try:
            protected_url = make_url(protected)
        except Exception:
            raise TargetBackupError("backup_target_invalid") from None
        protected_host = (protected_url.host or "").casefold()
        if (
            (protected_url.port or 5432) == TARGET_HOST_PORT
            and protected_host in {TARGET_HOST, "localhost", "::1"}
        ):
            raise TargetBackupError("backup_target_invalid")
    destination = Path(os.environ["LOCALAPPDATA"]) / "SchemaPilot" / "backups"
    try:
        if shutil.disk_usage(destination.parent).free < 100 * 1024 * 1024:
            raise TargetBackupError("backup_storage_insufficient")
    except OSError:
        raise TargetBackupError("backup_directory_invalid") from None
    return BackupConfiguration(
        enabled=True,
        backup_directory=destination,
        repository_root=repository_root,
        database_name=TARGET_DATABASE,
        database_host=TARGET_HOST,
        database_port=TARGET_HOST_PORT,
        database_user=BACKUP_ROLE,
        archive_format="custom",
        acl_verified=False,
    )


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Create one independent backup of the dedicated SchemaPilot target."
    )
    parser.add_argument(
        "--confirm-target-backup",
        action="store_true",
        help="confirm the target backup and narrowly scoped backup-role provisioning",
    )
    arguments = parser.parse_args(argv)
    if not arguments.confirm_target_backup:
        parser.error("--confirm-target-backup is required")
    repository_root = Path(__file__).resolve().parents[3]
    try:
        config = _backup_configuration_from_environment(repository_root)
        preflight_backup_directory(
            config.backup_directory, repository_root=repository_root
        )
        config = BackupConfiguration(
            **{**config.__dict__, "acl_verified": True}
        )
        validate_backup_configuration(config)
        target_id = _target_id_is_expected()
        final = run_backup(
            config,
            repository_root=repository_root,
            target_container_id=target_id,
        )
        manifest = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
        print(
            json.dumps(
                {
                    "status": "verified",
                    "backup_id": manifest["backup_id"],
                    "created_at_utc": manifest["created_at_utc"],
                    "directory": str(final),
                    "archive_size_bytes": manifest["archive"]["size_bytes"],
                    "archive_sha256": manifest["archive"]["sha256"],
                },
                sort_keys=True,
            )
        )
        return 0
    except TargetBackupError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print("backup_failed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
