"""Docker-backed PostgreSQL backup and isolated restore adapter.

All database tools run in a restricted PostgreSQL utility container. Passwords
remain in its mounted Docker secret volume and are copied only into tmpfs as a
temporary PGPASSFILE. The adapter accepts resource identities, never a URL.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import shlex
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.services.target_backup_provider import (
    BACKUP_ROLE,
    BackupCredentialRef,
    BackupProviderError,
    ValidatedBackupTarget,
)

_ID = re.compile(r"^[0-9a-f]{64}$")
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
_TARGET_REFERENCE = re.compile(r"^target_[a-z0-9_-]{16,120}$")
_POSTGRES_IMAGE_REFERENCE = re.compile(
    r"^(?P<repository>postgres):16-alpine@(?P<digest>sha256:[0-9a-f]{64})$"
)
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_RESTORE_ROLE = "schemapilot_phase10i_restore"
_RESTORE_SECRET = "/run/phase10i-restore-secrets/restore_password"
_BOOTSTRAP_ROLE = "postgres"
_BOOTSTRAP_SECRET = "/run/secrets/postgres_password"
_SUPPORTED_RESTORE_EXTENSIONS = {"plpgsql": {"version": "1.0", "schema": "pg_catalog"}}
_EXTENSION_TOC_ENTRY = re.compile(rb"^;\s*\d+;\s+\d+\s+\d+\s+EXTENSION\s+-\s+([A-Za-z0-9_-]+)\s*$")
_EXTENSION_CREATE = re.compile(
    rb"(?im)^\s*CREATE\s+EXTENSION\s+IF\s+NOT\s+EXISTS\s+"
    rb"([A-Za-z0-9_-]+)\s+WITH\s+SCHEMA\s+([A-Za-z0-9_-]+)"
    rb"(?:\s+VERSION\s+'([A-Za-z0-9_.+-]+)')?\s*;"
)
_FORBIDDEN_CONTAINERS = {"schemapilot-target-db"}
_FORBIDDEN_VOLUMES = {
    "schemapilot_target_data",
    "schemapilot_target_secrets",
    "schemapilot_target_init",
    "docker_schemapilot_app_data",
    "docker_schemapilot_demo_data",
    "docker_schemapilot_sandbox_data",
}
_FORBIDDEN_DATABASES = {
    "schemapilot",
    "schemapilot_target",
    "schemapilot_bookstore",
    "schemapilot_sandbox",
}


@dataclass(frozen=True)
class DockerBackupRuntime:
    """Pre-provisioned, Phase 10I-only Docker resource identities."""

    source_container: str
    source_container_id: str
    source_data_volume: str
    source_secret_volume: str
    utility_container: str
    utility_container_id: str
    backup_secret_volume: str
    internal_network: str
    restore_container: str
    restore_container_id: str
    restore_data_volume: str
    restore_secret_volume: str
    bootstrap_secret_volume: str
    source_database_name: str
    target_reference: str
    postgres_image_reference: str
    source_host_port: int | None = None

    def __post_init__(self) -> None:
        if (
            not all(
                _NAME.fullmatch(value)
                for value in (
                    self.source_container,
                    self.source_data_volume,
                    self.source_secret_volume,
                    self.utility_container,
                    self.backup_secret_volume,
                    self.internal_network,
                    self.restore_container,
                    self.restore_data_volume,
                    self.restore_secret_volume,
                    self.bootstrap_secret_volume,
                    self.source_database_name,
                )
            )
            or not _ID.fullmatch(self.source_container_id)
            or not _ID.fullmatch(self.utility_container_id)
            or not _ID.fullmatch(self.restore_container_id)
            or not _TARGET_REFERENCE.fullmatch(self.target_reference)
            or not _POSTGRES_IMAGE_REFERENCE.fullmatch(self.postgres_image_reference)
        ):
            raise ValueError("invalid Phase 10I Docker backup resource or image identity")
        if (
            self.source_container in _FORBIDDEN_CONTAINERS
            or self.utility_container in _FORBIDDEN_CONTAINERS
            or self.restore_container in _FORBIDDEN_CONTAINERS
            or self.source_database_name.casefold() in _FORBIDDEN_DATABASES
            or self.internal_network == "schemapilot-target-net"
        ):
            raise ValueError("protected database resources cannot be used for backup tests")
        if self.source_host_port is not None and not 1024 <= self.source_host_port <= 65535:
            raise ValueError("backup source loopback port is invalid")
        volumes = {
            self.source_data_volume,
            self.source_secret_volume,
            self.backup_secret_volume,
            self.restore_data_volume,
            self.restore_secret_volume,
            self.bootstrap_secret_volume,
        }
        if len(volumes) != 6 or volumes.intersection(_FORBIDDEN_VOLUMES):
            raise ValueError("backup resource volumes must be unique and test-only")
        container_ids = {
            self.source_container_id,
            self.utility_container_id,
            self.restore_container_id,
        }
        if len(container_ids) != 3:
            raise ValueError("source, utility, and restore containers must be distinct")


class DockerPostgresBackupBackend:
    """Run PostgreSQL backup and restore tools in verified isolated containers."""

    def __init__(self, *, runtime: DockerBackupRuntime, docker_context: str) -> None:
        self.runtime = runtime
        if docker_context != "desktop-linux":
            raise ValueError("Phase 10I test Docker context is not approved")
        self._docker_context = docker_context
        self.last_restore: Any | None = None
        self._bootstrap_window_open = False

    def validate_backup_credential(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> bool:
        self._assert_target_runtime(target)
        self._assert_source_and_utility()
        if (
            credential.role_name != BACKUP_ROLE
            or credential.secret_source != "target_backup_password"
        ):
            return False
        secret_check = self._docker_process(
            [
                "exec",
                "-u",
                "70:70",
                self.runtime.utility_container_id,
                "/bin/sh",
                "-c",
                "test -r /run/phase10i-backup-secrets/target_backup_password "
                "&& test \"$(stat -c '%u:%g:%a' "
                '/run/phase10i-backup-secrets/target_backup_password)" = 70:70:400',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if secret_check.returncode != 0:
            return False
        result = self._psql(
            target,
            credential,
            "SELECT current_user = 'schemapilot_target_backup' "
            f"AND current_database() = '{target.database_name}' "
            "AND current_setting('server_version_num')::integer / 10000 = 16 "
            "AND has_database_privilege(current_user, current_database(), 'CONNECT') "
            "AND NOT has_database_privilege(current_user, current_database(), 'CREATE') "
            "AND has_schema_privilege(current_user, 'bookstore', 'USAGE') "
            "AND has_schema_privilege(current_user, 'schemapilot_metadata', 'USAGE') "
            "AND NOT has_schema_privilege(current_user, 'bookstore', 'CREATE') "
            "AND NOT has_schema_privilege(current_user, 'schemapilot_metadata', 'CREATE') "
            "AND NOT EXISTS (SELECT 1 FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname IN ('bookstore','schemapilot_metadata') "
            "AND c.relkind IN ('r','p') AND (pg_get_userbyid(c.relowner)=current_user "
            "OR NOT has_table_privilege(current_user,c.oid,'SELECT') "
            "OR has_table_privilege(current_user,c.oid,'INSERT') "
            "OR has_table_privilege(current_user,c.oid,'UPDATE') "
            "OR has_table_privilege(current_user,c.oid,'DELETE') "
            "OR has_table_privilege(current_user,c.oid,'TRUNCATE'))) "
            "AND NOT EXISTS (SELECT 1 FROM pg_class c "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname IN ('bookstore','schemapilot_metadata') AND c.relkind='S' "
            "AND (NOT has_sequence_privilege(current_user,c.oid,'SELECT') "
            "OR has_sequence_privilege(current_user,c.oid,'UPDATE') "
            "OR has_sequence_privilege(current_user,c.oid,'USAGE'))) "
            "AND NOT (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication "
            "OR rolbypassrls FROM pg_roles WHERE rolname=current_user);",
        )
        return result.strip() == "t"

    def capture_target(self, target: ValidatedBackupTarget, credential: BackupCredentialRef) -> Any:
        self._assert_target_runtime(target)
        source_ip = self._assert_source_and_utility()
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
        try:
            identity = json.loads(self._psql(target, credential, identity_sql).strip())
        except Exception:
            raise RuntimeError("backup target identity query failed") from None
        if not _same_ip_address(identity.get("server_address"), source_ip):
            raise RuntimeError("backup endpoint identity failed")
        schema_fingerprint = self._schema_fingerprint(target, credential)
        data_fingerprint, row_counts = self._data_summary(target, credential)
        sequence_summary = self._sequence_summary(target, credential)
        extensions = self._extensions(target, credential)
        return self._snapshot(
            target,
            identity,
            schema_fingerprint,
            data_fingerprint,
            row_counts,
            sequence_summary,
            extensions,
        )

    def create_archive(
        self,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef,
        archive_path: Path,
    ) -> None:
        self._assert_target_runtime(target)
        self._assert_source_and_utility()
        command = [
            "pg_dump",
            "--format=custom",
            "--no-owner",
            "--no-acl",
            "--no-password",
            f"--host={self.runtime.source_container}",
            "--port=5432",
            f"--username={credential.role_name}",
            f"--dbname={target.database_name}",
        ]
        self._stream_to_file(credential, command, archive_path)

    def verify_archive(
        self,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef,
        archive_path: Path,
    ) -> bool:
        self._assert_target_runtime(target)
        self._assert_source_and_utility()
        try:
            with archive_path.open("rb") as archive:
                result = self._docker_process(
                    ["exec", "-i", self.runtime.utility_container_id, "pg_restore", "--list"],
                    stdin=archive,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            listing = result.stdout or b""
            if result.returncode != 0:
                return False
            with archive_path.open("rb") as archive:
                sql_result = self._docker_process(
                    [
                        "exec",
                        "-i",
                        self.runtime.utility_container_id,
                        "pg_restore",
                        "--file=-",
                        "--section=pre-data",
                    ],
                    stdin=archive,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            if sql_result.returncode != 0:
                return False
            _archive_extension_requirements(listing, sql_result.stdout or b"")
            return (
                b"SCHEMA - bookstore" in listing
                and b"SCHEMA - schemapilot_metadata" in listing
                and b"target_instance" in listing
                and b"TABLE DATA bookstore" in listing
            )
        except (OSError, subprocess.SubprocessError):
            return False

    def verify_restore(
        self,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef,
        archive_path: Path,
        expected_extensions: list[dict[str, Any]] | None = None,
    ) -> Any:
        restore_ip = self._assert_restore()
        del restore_ip  # NetworkMode=none is the isolation proof for the destination.
        restore_database = f"sp_restore_{uuid.uuid4().hex[:20]}"
        requirements, filtered_toc = self._archive_extension_plan(archive_path, expected_extensions)
        self._bootstrap_window_open = True
        try:
            available = self._available_extensions()
            _validate_extension_availability(requirements, available)
            self._prepare_restore_database(restore_database)
        except Exception:
            raise RuntimeError("isolated restore bootstrap failed") from None
        finally:
            self._bootstrap_window_open = False
        toc_path = f"/dev/shm/phase10i-restore-{uuid.uuid4().hex}.list"
        try:
            self._install_restore_extensions(restore_database, requirements)
            self._write_restore_toc(toc_path, filtered_toc)
            with archive_path.open("rb") as archive:
                restored = self._restore_process(
                    [
                        "pg_restore",
                        "--exit-on-error",
                        "--no-owner",
                        "--no-acl",
                        "--no-password",
                        f"--username={_RESTORE_ROLE}",
                        f"--dbname={restore_database}",
                        f"--use-list={toc_path}",
                        "-",
                    ],
                    stdin=archive,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            if restored.returncode != 0:
                raise RuntimeError("isolated PostgreSQL restore failed")
            removed = self._restore_process(
                ["rm", "-f", toc_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if removed.returncode != 0:
                raise RuntimeError("restore archive list cleanup failed")
            snapshot = self._capture_restore(target, restore_database)
            snapshot.isolated_restore_verified = True
            snapshot.restore_database_name = restore_database
            self.last_restore = snapshot
            return snapshot
        except Exception:
            toc_cleanup_failed = False
            try:
                toc_cleanup = self._restore_process(
                    ["rm", "-f", toc_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                toc_cleanup_failed = toc_cleanup.returncode != 0
            except Exception:
                toc_cleanup_failed = True
            cleanup = self._restore_process(
                [
                    "dropdb",
                    "--force",
                    "--if-exists",
                    "--no-password",
                    f"--username={_RESTORE_ROLE}",
                    "--dbname=postgres",
                    restore_database,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if cleanup.returncode != 0 or toc_cleanup_failed:
                raise RuntimeError(
                    "isolated restore failed and partial database cleanup failed"
                ) from None
            raise RuntimeError("isolated PostgreSQL restore failed") from None

    def _archive_extension_plan(
        self, archive_path: Path, expected_extensions: list[dict[str, Any]] | None
    ) -> tuple[list[tuple[str, str]], bytes]:
        with archive_path.open("rb") as archive:
            listing = self._docker_process(
                ["exec", "-i", self.runtime.utility_container_id, "pg_restore", "--list"],
                stdin=archive,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        if listing.returncode != 0:
            raise RuntimeError("PostgreSQL archive inventory failed")
        with archive_path.open("rb") as archive:
            restore_sql = self._docker_process(
                [
                    "exec",
                    "-i",
                    self.runtime.utility_container_id,
                    "pg_restore",
                    "--file=-",
                    "--section=pre-data",
                ],
                stdin=archive,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        if restore_sql.returncode != 0:
            raise RuntimeError("PostgreSQL extension inventory failed")
        toc = listing.stdout or b""
        required = _archive_extension_requirements(
            toc, restore_sql.stdout or b"", expected_extensions=expected_extensions
        )
        return required, _filter_extension_toc(toc, {name for name, _ in required})

    def _available_extensions(self) -> dict[str, dict[str, bool]]:
        query = """
SELECT COALESCE(json_object_agg(name, versions), '{}'::json)::text
FROM (
  SELECT name, json_object_agg(version, trusted) AS versions
  FROM pg_available_extension_versions
  GROUP BY name
) AS available;
"""
        result = self._bootstrap_process(
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "--no-password",
                f"--username={_BOOTSTRAP_ROLE}",
                "--dbname=postgres",
                "-c",
                query,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise RuntimeError("restore extension availability check failed")
        try:
            values = json.loads((result.stdout or b"").decode("utf-8").strip())
            if not isinstance(values, dict) or any(
                not isinstance(name, str)
                or not isinstance(versions, dict)
                or any(
                    not isinstance(version, str) or not isinstance(trusted, bool)
                    for version, trusted in versions.items()
                )
                for name, versions in values.items()
            ):
                raise ValueError
            return values
        except (UnicodeError, ValueError, TypeError):
            raise RuntimeError("restore extension availability check failed") from None

    def _prepare_restore_database(self, database_name: str) -> None:
        created = self._bootstrap_process(
            [
                "createdb",
                "--no-password",
                f"--username={_BOOTSTRAP_ROLE}",
                f"--owner={_RESTORE_ROLE}",
                "--template=template0",
                database_name,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if created.returncode != 0:
            cleanup = self._bootstrap_process(
                [
                    "dropdb",
                    "--force",
                    "--if-exists",
                    "--no-password",
                    f"--username={_BOOTSTRAP_ROLE}",
                    "--dbname=postgres",
                    database_name,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if cleanup.returncode != 0:
                raise RuntimeError("restore database preparation cleanup failed")
            raise RuntimeError("restore database preparation failed")

    def _install_restore_extensions(
        self, database_name: str, requirements: list[tuple[str, str]]
    ) -> None:
        inventory_query = (
            "SELECT COALESCE(json_agg(json_build_object('name', e.extname, "
            "'version', e.extversion, 'schema', n.nspname) ORDER BY e.extname), "
            "'[]'::json)::text FROM pg_extension e "
            "JOIN pg_namespace n ON n.oid=e.extnamespace;"
        )
        inventory = self._restore_process(
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "--no-password",
                f"--username={_RESTORE_ROLE}",
                f"--dbname={database_name}",
                "-c",
                inventory_query,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if inventory.returncode != 0:
            raise RuntimeError("restore extension inventory failed")
        try:
            rows = json.loads((inventory.stdout or b"").decode("utf-8").strip())
            existing = {
                row["name"]: (row["version"], row["schema"])
                for row in rows
                if isinstance(row, dict)
                and all(isinstance(row.get(key), str) for key in ("name", "version", "schema"))
            }
            if not isinstance(rows, list) or len(existing) != len(rows):
                raise ValueError
        except (UnicodeError, ValueError, TypeError):
            raise RuntimeError("restore extension inventory failed") from None
        expected = {name: version for name, version in requirements}
        if set(existing) - set(expected):
            raise RuntimeError("restore database contains an unexpected extension")
        for name, version in requirements:
            supported = _SUPPORTED_RESTORE_EXTENSIONS[name]
            observed = existing.get(name)
            if observed is not None:
                if observed != (version, supported["schema"]):
                    raise RuntimeError("restore database extension version is incompatible")
                continue
            statement = (
                f"CREATE EXTENSION {name} WITH SCHEMA {supported['schema']} VERSION '{version}';"
            )
            installed = self._restore_process(
                [
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "--no-password",
                    f"--username={_RESTORE_ROLE}",
                    f"--dbname={database_name}",
                    "-c",
                    statement,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if installed.returncode != 0:
                raise RuntimeError("restore extension installation failed")

    def _write_restore_toc(self, path: str, content: bytes) -> None:
        result = self._docker_process(
            [
                "exec",
                "-i",
                "-u",
                "70:70",
                self.runtime.restore_container_id,
                "/bin/sh",
                "-c",
                f"umask 077; cat > {shlex.quote(path)}",
            ],
            input=content,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise RuntimeError("restore archive list could not be staged")

    def _capture_restore(self, target: ValidatedBackupTarget, database_name: str) -> Any:
        self._assert_restore()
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
        try:
            raw = self._restore_process(
                [
                    "psql",
                    "-X",
                    "-A",
                    "-t",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "--no-password",
                    f"--username={_RESTORE_ROLE}",
                    f"--dbname={database_name}",
                    "-c",
                    identity_sql,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            identity = json.loads((raw.stdout or b"").decode("utf-8").strip())
            if raw.returncode != 0 or identity.get("database_name") != database_name:
                raise ValueError
            identity["database_name"] = target.database_name
            schema_fingerprint = self._restore_schema_fingerprint(database_name)
            data_fingerprint, row_counts = self._restore_data_summary(database_name)
            sequences = self._restore_sequence_summary(database_name)
            extensions = self._restore_extensions(database_name)
            self._assert_restore_object_ownership(database_name)
        except Exception:
            raise RuntimeError("isolated restore verification failed") from None
        snapshot = self._snapshot(
            target,
            identity,
            schema_fingerprint,
            data_fingerprint,
            row_counts,
            sequences,
            extensions,
        )
        # Preserve the source database binding for source/restore comparison;
        # the actual restore name is separately recorded on the result.
        snapshot.database_name = target.database_name
        return snapshot

    def _snapshot(
        self,
        target: ValidatedBackupTarget,
        identity: dict[str, Any],
        schema_fingerprint: str,
        data_fingerprint: str,
        row_counts: dict[str, int],
        sequences: list[dict[str, Any]],
        extensions: list[dict[str, Any]],
    ) -> Any:
        if (
            identity.get("database_name") != target.database_name
            and identity.get("database_name") != self.runtime.source_database_name
        ):
            raise RuntimeError("backup database identity failed")
        return SimpleNamespace(
            target_reference=self.runtime.target_reference,
            database_name=target.database_name,
            logical_target_name=identity.get("logical_target_name"),
            identity_marker_count=identity.get("identity_marker_count"),
            installation_uuid=identity.get("installation_uuid"),
            postgresql_version=identity.get("postgresql_version"),
            schema_fingerprint=schema_fingerprint,
            data_fingerprint=data_fingerprint,
            row_counts=row_counts,
            sequence_summary=sequences,
            extensions=extensions,
        )

    def _schema_fingerprint(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> str:
        command = [
            "pg_dump",
            "--schema-only",
            "--no-owner",
            "--no-acl",
            "--schema=bookstore",
            "--schema=schemapilot_metadata",
            "--no-password",
            f"--host={self.runtime.source_container}",
            "--port=5432",
            f"--username={credential.role_name}",
            f"--dbname={target.database_name}",
        ]
        schema_dump = _normalize_schema_dump(self._run_utility_bytes(credential, command))
        return "sha256:" + hashlib.sha256(schema_dump).hexdigest()

    def _data_summary(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> tuple[str, dict[str, int]]:
        table_query = (
            "SELECT schemaname || E'\\t' || tablename FROM pg_tables "
            "WHERE schemaname='bookstore' ORDER BY tablename;"
        )
        tables = self._psql(target, credential, table_query).splitlines()
        rows = []
        for row in tables:
            if not row.strip():
                continue
            schema, table = _split_table(row)
            result = self._psql(target, credential, _table_fingerprint_query(schema, table))
            rows.append(self._table_fingerprint_row(result, schema, table))
        return _fingerprint_rows(rows)

    def _sequence_summary(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT COALESCE(json_agg(json_build_object("
            "'name', schemaname || '.' || sequencename, 'data_type', data_type, "
            "'start_value', start_value, 'minimum', min_value, 'maximum', max_value, "
            "'increment', increment_by, 'cycle', cycle, 'last_value', last_value) "
            "ORDER BY schemaname, sequencename), '[]'::json)::text "
            "FROM pg_sequences WHERE schemaname='bookstore';"
        )
        return json.loads(self._psql(target, credential, sql).strip())

    def _extensions(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT COALESCE(json_agg(json_build_object('name', extname, "
            "'version', extversion) ORDER BY extname), '[]'::json)::text "
            "FROM pg_extension;"
        )
        return json.loads(self._psql(target, credential, sql).strip())

    def _restore_schema_fingerprint(self, database_name: str) -> str:
        command = [
            "pg_dump",
            "--schema-only",
            "--no-owner",
            "--no-acl",
            "--schema=bookstore",
            "--schema=schemapilot_metadata",
            "--no-password",
            f"--username={_RESTORE_ROLE}",
            f"--dbname={database_name}",
        ]
        result = self._restore_process(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise RuntimeError("restore schema fingerprint failed")
        schema_dump = _normalize_schema_dump(result.stdout or b"")
        return "sha256:" + hashlib.sha256(schema_dump).hexdigest()

    def _restore_data_summary(self, database_name: str) -> tuple[str, dict[str, int]]:
        table_query = (
            "SELECT schemaname || E'\\t' || tablename FROM pg_tables "
            "WHERE schemaname='bookstore' ORDER BY tablename;"
        )
        tables = self._restore_psql(database_name, table_query).splitlines()
        rows = []
        for row in tables:
            if not row.strip():
                continue
            schema, table = _split_table(row)
            result = self._restore_psql(database_name, _table_fingerprint_query(schema, table))
            rows.append(self._table_fingerprint_row(result, schema, table))
        return _fingerprint_rows(rows)

    def _restore_psql(self, database_name: str, sql: str) -> str:
        result = self._restore_process(
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "-F",
                "\t",
                "-v",
                "ON_ERROR_STOP=1",
                "--no-password",
                f"--username={_RESTORE_ROLE}",
                f"--dbname={database_name}",
                "-f",
                "-",
            ],
            input=sql.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise RuntimeError("restore metadata query failed")
        return (result.stdout or b"").decode("utf-8")

    @staticmethod
    def _table_fingerprint_row(result: str, schema: str, table: str) -> str:
        fields = result.strip().split("\t")
        if (
            len(fields) != 2
            or not fields[0].isdigit()
            or not re.fullmatch(r"[0-9a-f]{32}", fields[1])
        ):
            raise RuntimeError("PostgreSQL table fingerprint output was invalid")
        return f"{schema}.{table}\t{fields[0]}\t{fields[1]}"

    def _restore_sequence_summary(self, database_name: str) -> list[dict[str, Any]]:
        sql = (
            "SELECT COALESCE(json_agg(json_build_object("
            "'name', schemaname || '.' || sequencename, 'data_type', data_type, "
            "'start_value', start_value, 'minimum', min_value, 'maximum', max_value, "
            "'increment', increment_by, 'cycle', cycle, 'last_value', last_value) "
            "ORDER BY schemaname, sequencename), '[]'::json)::text "
            "FROM pg_sequences WHERE schemaname='bookstore';"
        )
        result = self._restore_process(
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "-v",
                "ON_ERROR_STOP=1",
                "--no-password",
                f"--username={_RESTORE_ROLE}",
                f"--dbname={database_name}",
                "-c",
                sql,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise RuntimeError("restore sequence verification failed")
        return json.loads((result.stdout or b"").decode("utf-8").strip())

    def _restore_extensions(self, database_name: str) -> list[dict[str, Any]]:
        sql = (
            "SELECT COALESCE(json_agg(json_build_object('name', extname, "
            "'version', extversion) ORDER BY extname), '[]'::json)::text "
            "FROM pg_extension;"
        )
        result = self._restore_process(
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "-v",
                "ON_ERROR_STOP=1",
                "--no-password",
                f"--username={_RESTORE_ROLE}",
                f"--dbname={database_name}",
                "-c",
                sql,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0:
            raise RuntimeError("restore extension verification failed")
        return json.loads((result.stdout or b"").decode("utf-8").strip())

    def _assert_restore_object_ownership(self, database_name: str) -> None:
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
  'unexpected_owner_count', (
    SELECT count(*) FROM owned_objects WHERE owner <> '{_RESTORE_ROLE}'
  ),
  'unexpected_grant_count', (
    SELECT count(*) FROM acl_entries
    WHERE grantee <> (SELECT oid FROM pg_roles WHERE rolname = '{_RESTORE_ROLE}')
  ),
  'unexpected_database_grant_count', (
    SELECT count(*) FROM database_acl_entries
    WHERE grantee <> (SELECT oid FROM pg_roles WHERE rolname = '{_RESTORE_ROLE}')
      AND NOT (grantee = 0 AND privilege_type IN ('CONNECT', 'TEMPORARY'))
  )
)::text;
"""
        result = self._restore_process(
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "-v",
                "ON_ERROR_STOP=1",
                "--no-password",
                f"--username={_RESTORE_ROLE}",
                f"--dbname={database_name}",
                "-c",
                query,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            values = json.loads((result.stdout or b"").decode("utf-8").strip())
            valid = (
                result.returncode == 0
                and values.get("database_name") == database_name
                and values.get("restore_role") == _RESTORE_ROLE
                and values.get("application_schema_count") == 2
                and values.get("unexpected_owner_count") == 0
                and values.get("unexpected_grant_count") == 0
                and values.get("unexpected_database_grant_count") == 0
            )
        except (UnicodeError, ValueError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise RuntimeError("restore ownership or privilege verification failed")

    def _psql(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef, sql: str
    ) -> str:
        result = self._run_utility(
            credential,
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "-F",
                "\t",
                "-v",
                "ON_ERROR_STOP=1",
                "--no-password",
                "-h",
                self.runtime.source_container,
                "-p",
                "5432",
                "-U",
                credential.role_name,
                "-d",
                target.database_name,
                "-f",
                "-",
            ],
            input=sql.encode("utf-8"),
            stdout=subprocess.PIPE,
        )
        if result.returncode != 0:
            raise RuntimeError("backup metadata query failed")
        return (result.stdout or b"").decode("utf-8")

    def _run_utility_bytes(self, credential: BackupCredentialRef, command: list[str]) -> bytes:
        result = self._run_utility(credential, command, stdout=subprocess.PIPE)
        if result.returncode != 0:
            raise RuntimeError("PostgreSQL backup tool failed")
        return result.stdout or b""

    def _run_utility(
        self, credential: BackupCredentialRef, command: list[str], **kwargs: Any
    ) -> Any:
        script = _credential_shell()
        docker_args = [
            "exec",
            "-i",
            self.runtime.utility_container_id,
            "/bin/sh",
            "-c",
            script,
            "phase10i-backup",
            self.runtime.source_container,
            "5432",
            self.runtime.source_database_name,
            credential.role_name,
            *command,
        ]
        return self._docker_process(docker_args, stderr=subprocess.DEVNULL, **kwargs)

    def _stream_to_file(
        self, credential: BackupCredentialRef, command: list[str], path: Path
    ) -> None:
        with path.open("xb") as archive:
            process = self._docker_process(
                [
                    "exec",
                    self.runtime.utility_container_id,
                    "/bin/sh",
                    "-c",
                    _credential_shell(),
                    "phase10i-backup",
                    self.runtime.source_container,
                    "5432",
                    self.runtime.source_database_name,
                    credential.role_name,
                    *command,
                ],
                stdout=archive,
                stderr=subprocess.DEVNULL,
            )
            archive.flush()
            if process.returncode != 0:
                raise RuntimeError("PostgreSQL archive generation failed")

    def _assert_target_runtime(self, target: ValidatedBackupTarget) -> None:
        if (
            target.connection_descriptor != self.runtime
            or target.database_name != self.runtime.source_database_name
            or target.target_reference != self.runtime.target_reference
        ):
            raise BackupProviderError("backup_target_identity_unverified")

    def _assert_source_and_utility(self) -> str:
        source = self._inspect_container(self.runtime.source_container_id)
        utility = self._inspect_container(self.runtime.utility_container_id)
        network = self._inspect_network(self.runtime.internal_network)
        try:
            image = self._inspect_postgres_image()
            _verify_postgres_image(source, self.runtime.postgres_image_reference, image)
            _verify_postgres_image(utility, self.runtime.postgres_image_reference, image)
        except RuntimeError:
            raise RuntimeError("Phase 10I source or utility image is invalid") from None
        if (
            source.get("Name") != f"/{self.runtime.source_container}"
            or source.get("State", {}).get("Status") != "running"
            or source.get("State", {}).get("Health", {}).get("Status") != "healthy"
            or utility.get("Name") != f"/{self.runtime.utility_container}"
            or utility.get("State", {}).get("Status") != "running"
            or utility.get("Config", {}).get("User") != "70:70"
            or utility.get("HostConfig", {}).get("ReadonlyRootfs") is not True
            or utility.get("HostConfig", {}).get("CapDrop") != ["ALL"]
            or any(
                entry.split("=", 1)[0] in {"PGPASSWORD", "POSTGRES_PASSWORD"}
                for entry in utility.get("Config", {}).get("Env", [])
            )
            or network.get("Internal") is not True
        ):
            raise RuntimeError("Phase 10I source or utility isolation check failed")
        if source.get("Id") != self.runtime.source_container_id:
            raise RuntimeError("Phase 10I source container identity changed")
        if utility.get("Id") != self.runtime.utility_container_id:
            raise RuntimeError("Phase 10I utility container identity changed")
        source_mounts = _named_volume_mounts(source.get("Mounts", []))
        utility_mounts = _named_volume_mounts(utility.get("Mounts", []))
        if source_mounts != {
            self.runtime.source_data_volume: True,
            self.runtime.source_secret_volume: False,
        } or utility_mounts != {self.runtime.backup_secret_volume: False}:
            raise RuntimeError("Phase 10I source or utility mounts are invalid")
        utility_tmpfs = utility.get("HostConfig", {}).get("Tmpfs", {})
        if "/var/lib/postgresql/data" not in utility_tmpfs:
            raise RuntimeError("Phase 10I utility data must remain in tmpfs")
        if not _has_password_file_env(source.get("Config", {}).get("Env", [])):
            raise RuntimeError("Phase 10I source credential environment is invalid")
        source_networks = source.get("NetworkSettings", {}).get("Networks", {})
        utility_networks = utility.get("NetworkSettings", {}).get("Networks", {})
        if set(source_networks) != {self.runtime.internal_network} or set(utility_networks) != {
            self.runtime.internal_network
        }:
            raise RuntimeError("Phase 10I network isolation check failed")
        source_bindings = source.get("HostConfig", {}).get("PortBindings") or {}
        expected_source_bindings = (
            {}
            if self.runtime.source_host_port is None
            else {
                "5432/tcp": [
                    {"HostIp": "127.0.0.1", "HostPort": str(self.runtime.source_host_port)}
                ]
            }
        )
        if source_bindings != expected_source_bindings or any(
            (utility.get("HostConfig", {}).get("PortBindings") or {}).values()
        ):
            raise RuntimeError("Phase 10I source or utility published an unexpected port")
        network_members = {value.get("Name") for value in network.get("Containers", {}).values()}
        if network_members != {
            self.runtime.source_container,
            self.runtime.utility_container,
        }:
            raise RuntimeError("Phase 10I network has unexpected members")
        self._assert_tool_major_version("pg_dump", self.runtime.utility_container_id)
        self._assert_tool_major_version("pg_restore", self.runtime.utility_container_id)
        return str(source_networks[self.runtime.internal_network].get("IPAddress", ""))

    def _assert_restore(self) -> None:
        restore = self._inspect_container(self.runtime.restore_container_id)
        try:
            image = self._inspect_postgres_image()
            _verify_postgres_image(restore, self.runtime.postgres_image_reference, image)
        except RuntimeError:
            raise RuntimeError("Phase 10I restore image is invalid") from None
        environment = dict(
            entry.split("=", 1)
            for entry in restore.get("Config", {}).get("Env", [])
            if "=" in entry
        )
        if "PGPASSWORD" in environment or "POSTGRES_PASSWORD" in environment:
            raise RuntimeError("Phase 10I restore credentials must use protected files")
        if (
            restore.get("Id") != self.runtime.restore_container_id
            or restore.get("Name") != f"/{self.runtime.restore_container}"
            or restore.get("State", {}).get("Status") != "running"
            or restore.get("State", {}).get("Health", {}).get("Status") != "healthy"
            or restore.get("HostConfig", {}).get("NetworkMode") != "none"
            or any((restore.get("HostConfig", {}).get("PortBindings") or {}).values())
            or not _has_password_file_env(restore.get("Config", {}).get("Env", []))
            or environment.get("POSTGRES_USER") != _BOOTSTRAP_ROLE
        ):
            raise RuntimeError("Phase 10I restore isolation check failed")
        mounts = _named_volume_mounts(restore.get("Mounts", []))
        if mounts != {
            self.runtime.restore_data_volume: True,
            self.runtime.restore_secret_volume: False,
            self.runtime.bootstrap_secret_volume: False,
        }:
            raise RuntimeError("Phase 10I restore mounts are invalid")
        mount_details = {
            mount.get("Name"): (mount.get("Destination"), bool(mount.get("RW")))
            for mount in restore.get("Mounts", [])
            if mount.get("Type") == "volume" and mount.get("Name")
        }
        if (
            mount_details
            != {
                self.runtime.restore_data_volume: ("/var/lib/postgresql/data", True),
                self.runtime.restore_secret_volume: (
                    "/run/phase10i-restore-secrets",
                    False,
                ),
                self.runtime.bootstrap_secret_volume: ("/run/secrets", False),
            }
            or len(restore.get("Mounts", [])) != 3
        ):
            raise RuntimeError("Phase 10I restore mounts are invalid")
        try:
            initdb_args = shlex.split(environment.get("POSTGRES_INITDB_ARGS", ""))
        except ValueError:
            raise RuntimeError(
                "Phase 10I restore authentication configuration is invalid"
            ) from None
        if not _has_scram_local_auth(initdb_args):
            raise RuntimeError("Phase 10I restore authentication configuration is invalid")
        secret_check = self._docker_process(
            [
                "exec",
                "-u",
                "70:70",
                self.runtime.restore_container_id,
                "/bin/sh",
                "-c",
                f"test -r {_RESTORE_SECRET} && test \"$(stat -c '%u:%g:%a' "
                f'{_RESTORE_SECRET})" = 70:70:400',
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if secret_check.returncode != 0:
            raise RuntimeError("Phase 10I restore login secret is unavailable")
        bootstrap_secret_check = self._docker_process(
            [
                "exec",
                "-u",
                "70:70",
                self.runtime.restore_container_id,
                "/bin/sh",
                "-c",
                "test -r /run/secrets/postgres_password && "
                "test \"$(stat -c '%u:%g:%a' /run/secrets/postgres_password)\" = 70:70:400",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if bootstrap_secret_check.returncode != 0:
            raise RuntimeError("Phase 10I restore bootstrap secret is unavailable")
        self._assert_restore_login()
        self._assert_tool_major_version("pg_restore", self.runtime.restore_container_id)
        return None

    def _assert_restore_login(self) -> None:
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
        result = self._restore_process(
            [
                "psql",
                "-X",
                "-A",
                "-t",
                "--no-password",
                f"--username={_RESTORE_ROLE}",
                "--dbname=postgres",
                "-c",
                query,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            error = (result.stderr or b"").decode("utf-8", "replace").casefold()
            if "password authentication failed" in error or "no password supplied" in error:
                raise RuntimeError("Phase 10I restore login authentication failed")
            raise RuntimeError("Phase 10I restore login identity query failed")
        try:
            identity = json.loads((result.stdout or b"").decode("utf-8").strip())
            valid = (
                identity.get("role_name") == _RESTORE_ROLE
                and identity.get("superuser") is False
                and identity.get("createdb") is True
                and identity.get("createrole") is False
                and identity.get("replication") is False
                and identity.get("bypassrls") is False
                and identity.get("inherit") is False
                and identity.get("no_memberships") is True
                and str(identity.get("postgresql_version", "")).startswith("16.")
            )
        except (UnicodeError, ValueError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise RuntimeError("Phase 10I restore login privileges are invalid")
        self._assert_local_scram_hba()

    def _assert_local_scram_hba(self) -> None:
        result = self._docker_process(
            [
                "exec",
                "-u",
                "70:70",
                self.runtime.restore_container_id,
                "cat",
                "/var/lib/postgresql/data/pg_hba.conf",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            configuration = (result.stdout or b"").decode("utf-8")
            valid = result.returncode == 0 and _has_scram_local_hba(configuration)
        except UnicodeError:
            valid = False
        if not valid:
            raise RuntimeError("Phase 10I restore local authentication configuration is invalid")

    def _restore_process(self, args: list[str], **kwargs: Any) -> Any:
        return self._docker_process(
            [
                "exec",
                "-i",
                "-u",
                "70:70",
                self.runtime.restore_container_id,
                "/bin/sh",
                "-c",
                _restore_credential_shell(),
                "phase10i-restore",
                *args,
            ],
            **kwargs,
        )

    def _bootstrap_process(self, args: list[str], **kwargs: Any) -> Any:
        if not self._bootstrap_window_open:
            raise RuntimeError("restore bootstrap credentials are outside the bootstrap phase")
        return self._docker_process(
            [
                "exec",
                "-i",
                "-u",
                "70:70",
                self.runtime.restore_container_id,
                "/bin/sh",
                "-c",
                _bootstrap_credential_shell(),
                "phase10i-bootstrap",
                *args,
            ],
            **kwargs,
        )

    def _inspect_container(self, container_id: str) -> dict[str, Any]:
        result = self._docker_process(["inspect", container_id], stdout=subprocess.PIPE)
        if result.returncode != 0:
            raise RuntimeError("Phase 10I container inspection failed")
        try:
            item = json.loads((result.stdout or b"{}").decode("utf-8"))[0]
            return item
        except (IndexError, ValueError, TypeError):
            raise RuntimeError("Phase 10I container inspection failed") from None

    def _inspect_postgres_image(self) -> dict[str, Any]:
        result = self._docker_process(
            ["image", "inspect", self.runtime.postgres_image_reference],
            stdout=subprocess.PIPE,
        )
        if result.returncode != 0:
            raise RuntimeError("Phase 10I PostgreSQL image inspection failed")
        try:
            images = json.loads((result.stdout or b"{}").decode("utf-8"))
            if not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
                raise ValueError
            return images[0]
        except (UnicodeError, ValueError, TypeError):
            raise RuntimeError("Phase 10I PostgreSQL image inspection failed") from None

    def _inspect_network(self, network: str) -> dict[str, Any]:
        result = self._docker_process(["network", "inspect", network], stdout=subprocess.PIPE)
        if result.returncode != 0:
            raise RuntimeError("Phase 10I network inspection failed")
        try:
            return json.loads((result.stdout or b"{}").decode("utf-8"))[0]
        except (IndexError, ValueError, TypeError):
            raise RuntimeError("Phase 10I network inspection failed") from None

    def _assert_tool_major_version(self, tool: str, container_id: str) -> None:
        result = self._docker_process(
            ["exec", container_id, tool, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode != 0 or not re.search(rb"PostgreSQL\) 16\.", result.stdout or b""):
            raise RuntimeError("PostgreSQL backup tool version is incompatible")

    def _docker_process(self, args: list[str], **kwargs: Any) -> Any:
        try:
            return subprocess.run(
                ["docker", "--context", self._docker_context, *args],
                check=False,
                **kwargs,
            )
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("Phase 10I Docker operation failed") from None


def _credential_shell() -> str:
    return r"""set -eu
host=$1
port=$2
database=$3
role=$4
shift 4
secret=/run/phase10i-backup-secrets/target_backup_password
test -f "$secret" && test -r "$secret"
password=$(tr -d '\r\n' < "$secret")
case "$password" in *:*|*\\*) exit 96 ;; esac
passfile=$(mktemp /dev/shm/phase10i-pgpass.XXXXXX)
trap 'rm -f "$passfile"; unset password' EXIT HUP INT TERM
printf '%s:%s:%s:%s:%s\n' "$host" "$port" "$database" "$role" "$password" > "$passfile"
unset password
chmod 0600 "$passfile"
export PGPASSFILE="$passfile"
"$@"
"""


def _restore_credential_shell() -> str:
    return rf"""set -eu
secret={_RESTORE_SECRET}
test -f "$secret" && test -r "$secret"
password=
if IFS= read -r password < "$secret" || [ -n "$password" ]; then
    :
else
    exit 1
fi
secret_bytes=$(wc -c < "$secret")
[ "$secret_bytes" -eq "${{#password}}" ] || exit 1
[ "${{#password}}" -ge 32 ] && [ "${{#password}}" -le 256 ] || exit 1
case "$password" in *[!A-Za-z0-9_+=/-]*) exit 1 ;; esac
passfile=$(mktemp /dev/shm/phase10i-restore-pgpass.XXXXXX)
trap 'rm -f "$passfile"; unset password' EXIT HUP INT TERM
printf '*:*:*:{_RESTORE_ROLE}:%s\n' "$password" > "$passfile"
unset password
chmod 0600 "$passfile"
export PGPASSFILE="$passfile"
unset PGPASSWORD PGHOSTADDR PGHOST
export PGHOST=/var/run/postgresql
exec "$@"
"""


def _bootstrap_credential_shell() -> str:
    return rf"""set -eu
secret={_BOOTSTRAP_SECRET}
test -f "$secret" && test -r "$secret"
password=
if IFS= read -r password < "$secret" || [ -n "$password" ]; then
    :
else
    exit 1
fi
secret_bytes=$(wc -c < "$secret")
[ "$secret_bytes" -eq "${{#password}}" ] || exit 1
[ "${{#password}}" -ge 32 ] && [ "${{#password}}" -le 256 ] || exit 1
case "$password" in *[!A-Za-z0-9_+=/-]*) exit 1 ;; esac
passfile=$(mktemp /dev/shm/phase10i-bootstrap-pgpass.XXXXXX)
trap 'rm -f "$passfile"; unset password' EXIT HUP INT TERM
printf '*:*:*:{_BOOTSTRAP_ROLE}:%s\n' "$password" > "$passfile"
unset password
chmod 0600 "$passfile"
export PGPASSFILE="$passfile"
unset PGPASSWORD PGHOSTADDR PGHOST
export PGHOST=/var/run/postgresql
exec "$@"
"""


def _verify_postgres_image(
    container: dict[str, Any], approved_reference: str, inspected_image: dict[str, Any]
) -> None:
    match = _POSTGRES_IMAGE_REFERENCE.fullmatch(approved_reference)
    if match is None:
        raise RuntimeError("Phase 10I PostgreSQL image identity is invalid")
    approved_repo_digest = f"{match.group('repository')}@{match.group('digest')}"
    repo_digests = inspected_image.get("RepoDigests")
    if (
        not isinstance(repo_digests, list)
        or not repo_digests
        or any(not isinstance(value, str) or "@" not in value for value in repo_digests)
    ):
        raise RuntimeError("Phase 10I PostgreSQL image identity is invalid")
    repository_digests = [
        value for value in repo_digests if value.partition("@")[0] == match.group("repository")
    ]
    if (
        container.get("Config", {}).get("Image") != approved_reference
        or not _IMAGE_ID.fullmatch(str(inspected_image.get("Id", "")))
        or container.get("Image") != inspected_image.get("Id")
        or repository_digests != [approved_repo_digest]
    ):
        raise RuntimeError("Phase 10I PostgreSQL image identity is invalid")


def _archive_extension_requirements(
    toc: bytes,
    restore_sql: bytes,
    *,
    expected_extensions: list[dict[str, Any]] | None = None,
) -> list[tuple[str, str]]:
    toc_names = []
    for line in toc.splitlines():
        if b" EXTENSION - " not in line:
            continue
        match = _EXTENSION_TOC_ENTRY.fullmatch(line)
        if match is None:
            raise RuntimeError("PostgreSQL archive extension metadata is invalid")
        toc_names.append(match.group(1).decode("ascii"))
    if len(toc_names) != len(set(toc_names)):
        raise RuntimeError("PostgreSQL archive contains duplicate extensions")
    creates: list[tuple[str, str, str | None]] = []
    for line in restore_sql.splitlines():
        if b"CREATE EXTENSION" not in line.upper():
            continue
        match = _EXTENSION_CREATE.fullmatch(line)
        if match is None:
            raise RuntimeError("PostgreSQL archive extension SQL is unsupported")
        creates.append(
            (
                match.group(1).decode("ascii"),
                match.group(2).decode("ascii"),
                match.group(3).decode("ascii") if match.group(3) else None,
            )
        )
    if {name for name, _, _ in creates} != set(toc_names) or len(creates) != len(toc_names):
        raise RuntimeError("PostgreSQL archive extension metadata is incomplete")
    expected_versions: dict[str, str] = {}
    if expected_extensions is not None:
        for extension in expected_extensions:
            if (
                not isinstance(extension, dict)
                or not isinstance(extension.get("name"), str)
                or not isinstance(extension.get("version"), str)
                or extension["name"] in expected_versions
            ):
                raise RuntimeError("PostgreSQL source extension metadata is invalid")
            expected_versions[extension["name"]] = extension["version"]
        if set(expected_versions) != set(toc_names):
            raise RuntimeError("PostgreSQL archive extensions do not match the source")
    requirements = []
    for name in toc_names:
        supported = _SUPPORTED_RESTORE_EXTENSIONS.get(name)
        match = next((item for item in creates if item[0] == name), None)
        if supported is None or match is None:
            raise RuntimeError(f"PostgreSQL extension is unsupported: {name}")
        _, schema, sql_version = match
        version = sql_version or expected_versions.get(name) or supported["version"]
        if (
            schema != supported["schema"]
            or version != supported["version"]
            or (name in expected_versions and version != expected_versions[name])
        ):
            raise RuntimeError(f"PostgreSQL extension version or schema is unsupported: {name}")
        requirements.append((name, version))
    return requirements


def _validate_extension_availability(
    requirements: list[tuple[str, str]], available: dict[str, dict[str, bool]]
) -> None:
    for name, version in requirements:
        supported = _SUPPORTED_RESTORE_EXTENSIONS.get(name)
        if (
            supported is None
            or version != supported["version"]
            or available.get(name, {}).get(version) is not True
        ):
            raise RuntimeError(f"PostgreSQL extension is unavailable or incompatible: {name}")


def _filter_extension_toc(toc: bytes, extension_names: set[str]) -> bytes:
    filtered = []
    seen = set()
    for line in toc.splitlines(keepends=True):
        if b" EXTENSION - " not in line:
            filtered.append(line)
            continue
        match = _EXTENSION_TOC_ENTRY.fullmatch(line.rstrip(b"\r\n"))
        if match is None:
            raise RuntimeError("PostgreSQL archive extension metadata is invalid")
        name = match.group(1).decode("ascii")
        if name not in extension_names or name in seen:
            raise RuntimeError("PostgreSQL archive extension plan is inconsistent")
        seen.add(name)
    if seen != extension_names:
        raise RuntimeError("PostgreSQL archive extension plan is incomplete")
    return b"".join(filtered)


def _has_scram_local_auth(args: list[str]) -> bool:
    methods = []
    for index, value in enumerate(args):
        if value == "--auth-local" and index + 1 < len(args):
            methods.append(args[index + 1])
        elif value.startswith("--auth-local="):
            methods.append(value.partition("=")[2])
    return bool(methods) and all(method == "scram-sha-256" for method in methods)


def _has_scram_local_hba(configuration: str) -> bool:
    local_rules = 0
    try:
        for raw_line in configuration.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            fields = shlex.split(line, comments=True)
            if not fields:
                continue
            if fields[0] in {"include", "include_if_exists", "include_dir"}:
                return False
            if fields[0] == "local":
                local_rules += 1
                if len(fields) < 4 or fields[3] != "scram-sha-256":
                    return False
    except ValueError:
        return False
    return local_rules > 0


def _fingerprint_rows(rows: list[str]) -> tuple[str, dict[str, int]]:
    normalized: list[tuple[str, int, str]] = []
    for row in rows:
        if not row.strip():
            continue
        try:
            table, count, digest = row.split("\t", 2)
            normalized.append((table, int(count), digest))
        except (ValueError, TypeError):
            raise RuntimeError("PostgreSQL data fingerprint output was invalid") from None
    normalized.sort()
    counts = {table: count for table, count, _ in normalized}
    fingerprint = hashlib.sha256(
        json.dumps(normalized, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    ).hexdigest()
    return f"sha256:{fingerprint}", counts


def _has_password_file_env(entries: list[str]) -> bool:
    variables = dict(entry.split("=", 1) for entry in entries if "=" in entry)
    return (
        "POSTGRES_PASSWORD" not in variables
        and variables.get("POSTGRES_PASSWORD_FILE") == "/run/secrets/postgres_password"
    )


def _named_volume_mounts(mounts: list[dict[str, Any]]) -> dict[str, bool]:
    """Return named Docker volumes; tmpfs mounts are validated separately."""
    return {
        str(mount["Name"]): bool(mount.get("RW"))
        for mount in mounts
        if mount.get("Type") == "volume" and mount.get("Name")
    }


def _same_ip_address(server_address: str | None, container_address: str) -> bool:
    """Compare PostgreSQL inet text with Docker's plain container IP."""
    try:
        return ipaddress.ip_interface(server_address).ip == ipaddress.ip_address(container_address)
    except (TypeError, ValueError):
        return False


def _split_table(value: str) -> tuple[str, str]:
    try:
        schema, table = value.split("\t", 1)
    except ValueError:
        raise RuntimeError("PostgreSQL table inventory was invalid") from None
    if schema != "bookstore" or not table or "\x00" in table:
        raise RuntimeError("PostgreSQL table inventory was invalid")
    return schema, table


def _table_fingerprint_query(schema: str, table: str) -> str:
    if schema != "bookstore" or not table or "\x00" in table:
        raise RuntimeError("PostgreSQL table inventory was invalid")
    quoted_schema = '"' + schema.replace('"', '""') + '"'
    quoted_table = '"' + table.replace('"', '""') + '"'
    return (
        "SELECT count(*), md5(COALESCE(string_agg(to_jsonb(t)::text, "
        "E'\\n' ORDER BY to_jsonb(t)::text), '')) FROM "
        f"{quoted_schema}.{quoted_table} AS t;"
    )


def _normalize_schema_dump(content: bytes) -> bytes:
    """Remove per-dump psql anti-tampering tokens before hashing DDL output."""
    return re.sub(rb"(?m)^\\(?:un)?restrict [^\r\n]+(?:\r?\n|$)", b"", content)
