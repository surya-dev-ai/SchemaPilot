"""Callable, server-side provider for identity-bound target backups.

The provider deliberately delegates database access and secret resolution to a
backend supplied by trusted application wiring. It never accepts an HTTP
request, a raw URL, or secret material. The legacy manually-confirmed backup
CLI remains a separate, pinned-target workflow.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

BACKUP_ROLE = "schemapilot_target_backup"
_TARGET_REFERENCE = re.compile(r"^target_[a-z0-9_-]{16,120}$")
_FINGERPRINT = re.compile(r"^sha256:[0-9a-f]{64}$")
_FORBIDDEN_DATABASES = {
    "schemapilot",
    "schemapilot_bookstore",
    "schemapilot_sandbox",
}


class BackupProviderError(RuntimeError):
    """Stable, non-sensitive error code for provider failures."""


_VALIDATION_TOKEN = object()


@dataclass(frozen=True, init=False)
class ValidatedBackupTarget:
    """Server-created target binding produced only after identity validation.

    ``expected_installation_uuid`` is private to the process and omitted from
    repr/manifest. The opaque target reference is an independently generated
    server-side identifier; it must never be derived from that UUID.
    """

    target_reference: str
    database_name: str
    expected_installation_uuid: str = field(repr=False)
    postgresql_major_version: int
    baseline_schema_fingerprint: str
    baseline_data_fingerprint: str
    connection_descriptor: Any = field(default=None, repr=False, compare=False)

    def __init__(
        self,
        *,
        target_reference: str,
        database_name: str,
        expected_installation_uuid: str,
        postgresql_major_version: int,
        baseline_schema_fingerprint: str,
        baseline_data_fingerprint: str,
        connection_descriptor: Any = None,
        _validation_token: object | None = None,
    ) -> None:
        if _validation_token is not _VALIDATION_TOKEN:
            raise BackupProviderError("backup_target_identity_unverified")
        for name, value in locals().copy().items():
            if name not in {"self", "_validation_token"}:
                object.__setattr__(self, name, value)

    @classmethod
    def from_verified_target(
        cls,
        *,
        target_reference: str,
        database_name: str,
        expected_installation_uuid: str,
        postgresql_major_version: int,
        baseline_schema_fingerprint: str,
        baseline_data_fingerprint: str,
        verified_installation_uuid: str,
        verified_database_name: str,
        verified_postgresql_version: str,
        connection_descriptor: Any = None,
    ) -> ValidatedBackupTarget:
        """Create a capability only after comparing verified server evidence.

        ``target_reference`` must come from protected server configuration. It
        is intentionally independent of the private installation UUID.
        """
        try:
            expected_uuid = str(uuid.UUID(expected_installation_uuid))
            observed_uuid = str(uuid.UUID(verified_installation_uuid))
            major = int(str(verified_postgresql_version).split(".", 1)[0])
        except (ValueError, AttributeError, TypeError):
            raise BackupProviderError("backup_target_identity_unverified") from None
        if not _TARGET_REFERENCE.fullmatch(target_reference or ""):
            raise BackupProviderError("backup_target_reference_unavailable")
        if (
            expected_uuid != observed_uuid
            or verified_database_name != database_name
            or major != postgresql_major_version
            or not _FINGERPRINT.fullmatch(baseline_schema_fingerprint or "")
            or not _FINGERPRINT.fullmatch(baseline_data_fingerprint or "")
        ):
            raise BackupProviderError("backup_target_identity_unverified")
        return cls(
            target_reference=target_reference,
            database_name=database_name,
            expected_installation_uuid=expected_uuid,
            postgresql_major_version=postgresql_major_version,
            baseline_schema_fingerprint=baseline_schema_fingerprint,
            baseline_data_fingerprint=baseline_data_fingerprint,
            connection_descriptor=connection_descriptor,
            _validation_token=_VALIDATION_TOKEN,
        )


@dataclass(frozen=True)
class BackupCredentialRef:
    """Opaque handle resolved by a trusted backend, never a password."""

    role_name: str
    secret_source: str = field(repr=False)


class BackupBackend(Protocol):
    """Trusted adapter for database metadata, dump, archive and restore work."""

    def validate_backup_credential(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> bool: ...

    def capture_target(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> Any: ...

    def create_archive(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef, archive_path: Path
    ) -> None: ...

    def verify_archive(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef, archive_path: Path
    ) -> bool: ...

    def verify_restore(
        self,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef,
        archive_path: Path,
        expected_extensions: list[dict[str, Any]],
    ) -> Any: ...


class TargetBackupProvider:
    """Create independently verified, atomically finalized backup artifacts."""

    def __init__(
        self,
        *,
        backend: BackupBackend,
        repository_root: Path,
        storage_preflight: Callable[[Path, Path], None] | None = None,
    ) -> None:
        self._backend = backend
        self._repository_root = repository_root
        self._storage_preflight = storage_preflight

    def create_backup(
        self,
        *,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef | None,
        destination: Path,
    ) -> Path:
        self._validate_target(target)
        self._validate_credential(credential)
        root = self._validated_destination(destination)
        try:
            credential_available = self._backend.validate_backup_credential(target, credential)
        except BackupProviderError:
            raise
        except Exception:
            credential_available = False
        if credential_available is not True:
            raise BackupProviderError("backup_credentials_unavailable")
        try:
            baseline = self._capture(target, credential)
            self._assert_matches_declared_baseline(target, baseline)
        except BackupProviderError:
            raise
        except Exception:
            raise BackupProviderError("backup_target_identity_unverified") from None

        backup_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
        staging = root / f"{backup_id}.partial"
        final = root / backup_id
        try:
            staging.mkdir(mode=0o700, parents=False, exist_ok=False)
            archive = staging / "archive.dump"
            self._backend.create_archive(target, credential, archive)
            if not archive.is_file() or archive.stat().st_size <= 0:
                raise BackupProviderError("backup_archive_invalid")
            try:
                archive_valid = self._backend.verify_archive(target, credential, archive)
            except Exception:
                archive_valid = False
            if not archive_valid:
                raise BackupProviderError("backup_archive_invalid")

            checksum = _sha256(archive)
            size = archive.stat().st_size
            checksum_content = f"{checksum}  archive.dump\n".encode("ascii")
            _write_fsynced(staging / "archive.sha256", checksum_content)
            if (staging / "archive.sha256").read_text(encoding="ascii") != (
                f"{_sha256(archive)}  archive.dump\n"
            ):
                raise BackupProviderError("backup_archive_integrity_failed")

            try:
                restored = self._backend.verify_restore(
                    target,
                    credential,
                    archive,
                    expected_extensions=baseline.extensions,
                )
            except Exception:
                raise BackupProviderError("backup_restore_verification_failed") from None
            if (
                getattr(restored, "isolated_restore_verified", False) is not True
                or getattr(restored, "restore_database_name", None) == target.database_name
            ):
                raise BackupProviderError("backup_restore_verification_failed")
            self._assert_same_snapshot(baseline, restored, "backup_restore_mismatch")

            # Detect non-snapshot external changes during archive generation.
            # The backend should use an exported snapshot where supported.
            try:
                after = self._capture(target, credential)
            except Exception:
                raise BackupProviderError("backup_target_changed") from None
            self._assert_same_snapshot(baseline, after, "backup_target_changed")

            manifest = self._manifest(
                backup_id=backup_id,
                target=target,
                snapshot=baseline,
                archive_size=size,
                checksum=checksum,
            )
            manifest_tmp = staging / "manifest.json.tmp"
            manifest_bytes = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode("utf-8")
            _write_fsynced(manifest_tmp, manifest_bytes)
            if json.loads(manifest_tmp.read_text(encoding="utf-8")) != manifest:
                raise BackupProviderError("backup_manifest_invalid")
            if _sha256(archive) != checksum or archive.stat().st_size != size:
                raise BackupProviderError("backup_archive_integrity_failed")
            manifest_tmp.replace(staging / "manifest.json")
            _fsync_directory(staging)
            if final.exists():
                raise BackupProviderError("backup_id_conflict")
            staging.replace(final)
            _fsync_directory(root)
            return final
        except BackupProviderError:
            raise
        except (OSError, ValueError, TypeError, KeyError):
            raise BackupProviderError("backup_failed") from None

    @staticmethod
    def _validate_target(target: ValidatedBackupTarget) -> None:
        if not isinstance(target, ValidatedBackupTarget):
            raise BackupProviderError("backup_target_identity_unverified")
        if not isinstance(target.target_reference, str) or not _TARGET_REFERENCE.fullmatch(
            target.target_reference
        ):
            raise BackupProviderError("backup_target_reference_unavailable")
        if (
            not target.database_name
            or target.database_name.casefold() in _FORBIDDEN_DATABASES
            or target.postgresql_major_version != 16
            or not _FINGERPRINT.fullmatch(target.baseline_schema_fingerprint)
            or not _FINGERPRINT.fullmatch(target.baseline_data_fingerprint)
        ):
            raise BackupProviderError("backup_target_configuration_invalid")
        try:
            parsed = str(uuid.UUID(target.expected_installation_uuid))
        except (ValueError, AttributeError, TypeError):
            raise BackupProviderError("backup_target_identity_unverified") from None
        if parsed != target.expected_installation_uuid.casefold():
            raise BackupProviderError("backup_target_identity_unverified")

    @staticmethod
    def _validate_credential(credential: BackupCredentialRef | None) -> None:
        if credential is None or not credential.secret_source:
            raise BackupProviderError("backup_credentials_unavailable")
        if (
            credential.role_name != BACKUP_ROLE
            or credential.secret_source != "target_backup_password"
        ):
            raise BackupProviderError("backup_role_invalid")

    def _validated_destination(self, destination: Path) -> Path:
        try:
            root = destination.resolve(strict=False)
            repository = self._repository_root.resolve(strict=True)
            if root == repository or root.is_relative_to(repository):
                raise BackupProviderError("backup_storage_invalid")
            if not root.exists() or not root.is_dir():
                raise BackupProviderError("backup_storage_invalid")
            if self._storage_preflight is not None:
                self._storage_preflight(root, repository)
            elif os.name == "nt":
                from app.services.target_backup import preflight_backup_directory

                preflight_backup_directory(root, repository_root=repository)
            elif stat.S_IMODE(root.stat().st_mode) & 0o077:
                raise BackupProviderError("backup_storage_invalid")
            probe = root / f".provider-probe-{uuid.uuid4().hex}"
            with probe.open("xb") as stream:
                stream.write(b"probe")
                stream.flush()
                os.fsync(stream.fileno())
            probe.unlink()
            return root
        except BackupProviderError:
            raise
        except Exception:
            raise BackupProviderError("backup_storage_invalid") from None

    def _capture(self, target: ValidatedBackupTarget, credential: BackupCredentialRef) -> Any:
        try:
            snapshot = self._backend.capture_target(target, credential)
        except Exception:
            raise BackupProviderError("backup_target_identity_unverified") from None
        self._assert_snapshot_identity(target, snapshot)
        return snapshot

    @staticmethod
    def _assert_snapshot_identity(target: ValidatedBackupTarget, snapshot: Any) -> None:
        try:
            uuid_match = hmac.compare_digest(
                str(uuid.UUID(snapshot.installation_uuid)),
                target.expected_installation_uuid.casefold(),
            )
            version_major = int(str(snapshot.postgresql_version).split(".", 1)[0])
            valid = (
                uuid_match
                and snapshot.target_reference == target.target_reference
                and snapshot.database_name == target.database_name
                and snapshot.logical_target_name == target.database_name
                and snapshot.identity_marker_count == 1
                and version_major == target.postgresql_major_version
                and bool(snapshot.schema_fingerprint)
                and bool(snapshot.data_fingerprint)
            )
        except (AttributeError, ValueError, TypeError):
            valid = False
        if not valid:
            raise BackupProviderError("backup_target_identity_unverified")

    @staticmethod
    def _assert_matches_declared_baseline(target: ValidatedBackupTarget, snapshot: Any) -> None:
        if (
            snapshot.schema_fingerprint != target.baseline_schema_fingerprint
            or snapshot.data_fingerprint != target.baseline_data_fingerprint
        ):
            raise BackupProviderError("backup_target_changed")

    @staticmethod
    def _assert_same_snapshot(expected: Any, actual: Any, code: str) -> None:
        fields = (
            "target_reference",
            "database_name",
            "installation_uuid",
            "postgresql_version",
            "schema_fingerprint",
            "data_fingerprint",
            "row_counts",
            "sequence_summary",
            "extensions",
            "logical_target_name",
            "identity_marker_count",
        )
        try:
            same_identity = hmac.compare_digest(
                str(uuid.UUID(actual.installation_uuid)),
                str(uuid.UUID(expected.installation_uuid)),
            )
            same = same_identity and all(
                getattr(expected, name) == getattr(actual, name)
                for name in fields
                if name != "installation_uuid"
            )
        except (AttributeError, ValueError, TypeError):
            same = False
        if not same:
            raise BackupProviderError(code)

    @staticmethod
    def _manifest(
        *,
        backup_id: str,
        target: ValidatedBackupTarget,
        snapshot: Any,
        archive_size: int,
        checksum: str,
    ) -> dict[str, Any]:
        return {
            "manifest_version": 1,
            "backup_id": backup_id,
            "created_at_utc": datetime.now(UTC).isoformat(),
            "target": {
                "logical_name": snapshot.logical_target_name,
                "identity_status": "verified",
                "identity_reference": target.target_reference,
                "database_name": target.database_name,
                "postgresql_version": snapshot.postgresql_version,
            },
            "baseline": {
                "schema_fingerprint": snapshot.schema_fingerprint,
                "data_fingerprint": snapshot.data_fingerprint,
                "row_counts": snapshot.row_counts,
                "sequence_summary": snapshot.sequence_summary,
                "extensions": snapshot.extensions,
            },
            "archive": {
                "format": "postgresql-custom",
                "file": "archive.dump",
                "size_bytes": archive_size,
                "sha256": checksum,
            },
            "backup_role": BACKUP_ROLE,
            "restore_verification": "verified",
            "completion_status": "verified",
        }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_fsynced(path: Path, content: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _fsync_directory(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
