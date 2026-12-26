"""HTTP client adapter connecting TargetBackupProvider to isolated Phase 10I workers.

This backend adapter does not connect directly to databases or Docker.
It communicates with backup-worker via 'backup-control' and restore-worker via 'restore-control'.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.services.target_backup_provider import (
    BACKUP_ROLE,
    BackupCredentialRef,
    ValidatedBackupTarget,
)


class WorkerPostgresBackupBackend:
    """Implement BackupBackend using dedicated Phase 10I backup and restore workers."""

    def __init__(
        self,
        *,
        backup_worker_url: str = "http://phase10i-backup-worker:9100",
        restore_worker_url: str = "http://phase10i-restore-worker:9200",
        timeout: float = 60.0,
    ) -> None:
        self.backup_worker_url = backup_worker_url.rstrip("/")
        self.restore_worker_url = restore_worker_url.rstrip("/")
        self.timeout = timeout
        self.last_restore: Any | None = None

    def _post_json(self, url: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = json.dumps(data or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"worker returned status {resp.status}")
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as err:
            raise RuntimeError(f"worker request failed to {url}: {err}") from err

    def validate_backup_credential(
        self, target: ValidatedBackupTarget, credential: BackupCredentialRef
    ) -> bool:
        if (
            credential.role_name != BACKUP_ROLE
            or credential.secret_source != "target_backup_password"
        ):
            return False
        try:
            res = self._post_json(f"{self.backup_worker_url}/validate-credential")
            return res.get("valid") is True
        except Exception:
            return False

    def capture_target(self, target: ValidatedBackupTarget, credential: BackupCredentialRef) -> Any:
        res = self._post_json(f"{self.backup_worker_url}/capture-baseline")
        b = res.get("baseline", {})
        identity = b.get("identity", {})
        if identity.get("database_name") != target.database_name:
            raise RuntimeError("backup target database identity mismatch")
        return SimpleNamespace(
            target_reference=target.target_reference,
            database_name=target.database_name,
            logical_target_name=identity.get("logical_target_name"),
            identity_marker_count=identity.get("identity_marker_count"),
            installation_uuid=identity.get("installation_uuid"),
            postgresql_version=identity.get("postgresql_version"),
            schema_fingerprint=b.get("schema_fingerprint"),
            data_fingerprint=b.get("data_fingerprint"),
            row_counts=b.get("row_counts", {}),
            sequence_summary=b.get("sequence_summary", []),
            extensions=b.get("extensions", []),
        )

    def create_archive(
        self,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef,
        archive_path: Path,
    ) -> None:
        self._post_json(f"{self.backup_worker_url}/create-archive")
        download_url = f"{self.backup_worker_url}/download-archive"
        req = urllib.request.Request(download_url, method="GET")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"failed to download archive: status {resp.status}")
            data = resp.read()
            if not data:
                raise RuntimeError("downloaded archive is empty")
            archive_path.write_bytes(data)

    def verify_archive(
        self,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef,
        archive_path: Path,
    ) -> bool:
        if not archive_path.is_file() or archive_path.stat().st_size <= 0:
            return False
        res = self._post_json(f"{self.backup_worker_url}/verify-archive")
        return res.get("valid") is True

    def verify_restore(
        self,
        target: ValidatedBackupTarget,
        credential: BackupCredentialRef,
        archive_path: Path,
        expected_extensions: list[dict[str, Any]] | None = None,
    ) -> Any:
        content = archive_path.read_bytes()
        url = f"{self.restore_worker_url}/restore-archive"
        req = urllib.request.Request(
            url,
            data=content,
            headers={"Content-Type": "application/octet-stream"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"restore worker returned status {resp.status}")
                res = json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as err:
            raise RuntimeError(f"restore worker request failed: {err}") from err

        if res.get("isolated_restore_verified") is not True:
            raise RuntimeError("isolated restore verification failed")

        snapshot = SimpleNamespace(
            target_reference=target.target_reference,
            database_name=target.database_name,
            isolated_restore_verified=True,
            restore_database_name=res.get("restore_database_name"),
            installation_uuid=res.get("installation_uuid"),
            logical_target_name=res.get("logical_target_name"),
            identity_marker_count=res.get("identity_marker_count"),
            postgresql_version=res.get("postgresql_version"),
            schema_fingerprint=res.get("schema_fingerprint"),
            data_fingerprint=res.get("data_fingerprint"),
            row_counts=res.get("row_counts", {}),
            sequence_summary=res.get("sequence_summary", []),
            extensions=res.get("extensions", []),
        )
        self.last_restore = snapshot
        return snapshot
