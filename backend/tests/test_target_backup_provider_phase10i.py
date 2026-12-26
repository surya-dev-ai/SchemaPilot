"""RED contract tests for the Phase 10I server-side backup provider."""

from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
CLI_SOURCE = BACKEND_ROOT / "app" / "services" / "target_backup.py"
BACKUP_ROLE = "schemapilot_target_backup"
EXPECTED_UUID = "d0775f29-5d96-40ab-a43f-28a67c6ee76b"
REFERENCE = "target_phase10i_test_reference_01"
SCHEMA_FINGERPRINT = "sha256:" + "a" * 64
DATA_FINGERPRINT = "sha256:" + "b" * 64


def _api() -> Any:
    try:
        return importlib.import_module("app.services.target_backup_provider")
    except ModuleNotFoundError as exc:
        if exc.name == "app.services.target_backup_provider":
            pytest.fail("The Phase 10I backup-provider module is missing.")
        raise


def _target(api: Any, **overrides: object) -> Any:
    values: dict[str, object] = {
        "target_reference": REFERENCE,
        "database_name": "schemapilot_phase10i",
        "expected_installation_uuid": EXPECTED_UUID,
        "postgresql_major_version": 16,
        "baseline_schema_fingerprint": SCHEMA_FINGERPRINT,
        "baseline_data_fingerprint": DATA_FINGERPRINT,
    }
    values.update(overrides)
    return api.ValidatedBackupTarget.from_verified_target(
        **values,
        verified_installation_uuid=values["expected_installation_uuid"],
        verified_database_name=values["database_name"],
        verified_postgresql_version="16.15",
    )


def _credential(api: Any, **overrides: object) -> Any:
    values: dict[str, object] = {
        "role_name": BACKUP_ROLE,
        "secret_source": "target_backup_password",
    }
    values.update(overrides)
    return api.BackupCredentialRef(**values)


class _FakeBackend:
    def __init__(self, **overrides: object) -> None:
        self.overrides = overrides
        self.calls: list[str] = []
        self.capture_count = 0
        self.restore_expected_extensions: list[dict[str, str]] | None = None

    def validate_backup_credential(self, target: Any, credential: Any) -> bool:
        self.calls.append("credential")
        if self.overrides.get("credential_error"):
            raise self.overrides["credential_error"]
        return not self.overrides.get("credential_unavailable", False)

    def capture_target(self, target: Any, credential: Any) -> Any:
        self.calls.append("capture")
        self.capture_count += 1
        if self.overrides.get("capture_error"):
            raise RuntimeError("private target detail")
        return SimpleNamespace(
            target_reference=self.overrides.get("target_reference", target.target_reference),
            database_name=self.overrides.get("database_name", target.database_name),
            logical_target_name=self.overrides.get("logical_target_name", target.database_name),
            identity_marker_count=self.overrides.get("identity_marker_count", 1),
            installation_uuid=self.overrides.get(
                "installation_uuid", target.expected_installation_uuid
            ),
            postgresql_version=self.overrides.get("postgresql_version", "16.15"),
            schema_fingerprint=self.overrides.get(
                "schema_fingerprint", target.baseline_schema_fingerprint
            ),
            data_fingerprint=self.overrides.get(
                "data_fingerprint", target.baseline_data_fingerprint
            ),
            row_counts={"phase10i_probe": 2},
            sequence_summary=[],
            extensions=[{"name": "plpgsql", "version": "1.0"}],
        )

    def create_archive(self, target: Any, credential: Any, archive_path: Path) -> None:
        self.calls.append("dump")
        archive_path.write_bytes(b"phase10i-custom-archive")

    def verify_archive(self, target: Any, credential: Any, archive_path: Path) -> bool:
        self.calls.append("list")
        return bool(self.overrides.get("archive_valid", True))

    def verify_restore(
        self,
        target: Any,
        credential: Any,
        archive_path: Path,
        expected_extensions: list[dict[str, str]] | None = None,
    ) -> Any:
        self.calls.append("restore")
        self.restore_expected_extensions = expected_extensions
        if self.overrides.get("restore_error"):
            raise RuntimeError("private connection detail must not escape")
        restored = self.capture_target(target, credential)
        restored.isolated_restore_verified = self.overrides.get("restore_isolated", True)
        restored.restore_database_name = self.overrides.get(
            "restore_database_name", f"{target.database_name}_restore"
        )
        for field in ("schema_fingerprint", "data_fingerprint"):
            override = self.overrides.get(f"restore_{field}")
            if override is not None:
                setattr(restored, field, override)
        return restored


def _create(
    api: Any,
    tmp_path: Path,
    backend: _FakeBackend | None = None,
    **kwargs: object,
) -> Path:
    provider = api.TargetBackupProvider(
        backend=backend or _FakeBackend(),
        repository_root=REPO_ROOT,
        storage_preflight=lambda _destination, _repository: None,
    )
    destination = kwargs.pop("destination", tmp_path / "backups")
    if destination != REPO_ROOT / "backend" / ".phase10i-test-backup":
        Path(destination).mkdir(parents=True, exist_ok=True)
    return provider.create_backup(
        target=kwargs.pop("target", _target(api)),
        credential=kwargs.pop("credential", _credential(api)),
        destination=destination,
        **kwargs,
    )


def test_unavailable_or_wrong_target_identity_is_rejected(tmp_path: Path) -> None:
    api = _api()
    with pytest.raises(api.BackupProviderError, match="backup_target_identity_unverified"):
        _create(api, tmp_path, _FakeBackend(capture_error=True))
    with pytest.raises(api.BackupProviderError, match="backup_target_identity_unverified"):
        _create(
            api,
            tmp_path,
            _FakeBackend(installation_uuid="00000000-0000-0000-0000-000000000000"),
        )


def test_restore_receives_source_extension_manifest(tmp_path: Path) -> None:
    api = _api()
    backend = _FakeBackend()

    _create(api, tmp_path, backend)

    assert backend.restore_expected_extensions == [{"name": "plpgsql", "version": "1.0"}]


def test_missing_target_reference_is_rejected(tmp_path: Path) -> None:
    api = _api()
    with pytest.raises(api.BackupProviderError, match="backup_target_reference_unavailable"):
        _create(api, tmp_path, target=_target(api, target_reference=""))


def test_only_verified_target_descriptor_can_be_constructed() -> None:
    api = _api()
    with pytest.raises(api.BackupProviderError, match="backup_target_identity_unverified"):
        api.ValidatedBackupTarget(
            target_reference=REFERENCE,
            database_name="schemapilot_phase10i",
            expected_installation_uuid=EXPECTED_UUID,
            postgresql_major_version=16,
            baseline_schema_fingerprint=SCHEMA_FINGERPRINT,
            baseline_data_fingerprint=DATA_FINGERPRINT,
        )
    with pytest.raises(api.BackupProviderError, match="backup_target_identity_unverified"):
        api.ValidatedBackupTarget.from_verified_target(
            target_reference=REFERENCE,
            database_name="schemapilot_phase10i",
            expected_installation_uuid=EXPECTED_UUID,
            postgresql_major_version=16,
            baseline_schema_fingerprint=SCHEMA_FINGERPRINT,
            baseline_data_fingerprint=DATA_FINGERPRINT,
            verified_installation_uuid="00000000-0000-0000-0000-000000000000",
            verified_database_name="schemapilot_phase10i",
            verified_postgresql_version="16.15",
        )


def test_reference_bound_to_different_target_is_rejected(tmp_path: Path) -> None:
    api = _api()
    with pytest.raises(api.BackupProviderError, match="backup_target_identity_unverified"):
        _create(api, tmp_path, _FakeBackend(target_reference="target_other_installation_123"))


def test_backup_credential_is_required_and_distinct_from_execution_role(tmp_path: Path) -> None:
    api = _api()
    with pytest.raises(api.BackupProviderError, match="backup_credentials_unavailable"):
        _create(api, tmp_path, credential=None)
    with pytest.raises(api.BackupProviderError, match="backup_role_invalid"):
        _create(
            api,
            tmp_path,
            credential=_credential(api, role_name="schemapilot_target_execution"),
        )


def test_safe_target_identity_error_from_credential_validation_is_preserved(tmp_path: Path) -> None:
    api = _api()
    error = api.BackupProviderError("backup_target_identity_unverified")
    with pytest.raises(api.BackupProviderError, match="backup_target_identity_unverified"):
        _create(api, tmp_path, _FakeBackend(credential_error=error))
    with pytest.raises(api.BackupProviderError, match="backup_role_invalid"):
        _create(
            api,
            tmp_path,
            credential=_credential(api, secret_source="target_inspector_password"),
        )
    with pytest.raises(api.BackupProviderError, match="backup_credentials_unavailable"):
        _create(api, tmp_path, _FakeBackend(credential_unavailable=True))


def test_stale_schema_or_data_baseline_is_rejected(tmp_path: Path) -> None:
    api = _api()
    for field in ("schema_fingerprint", "data_fingerprint"):
        with pytest.raises(api.BackupProviderError, match="backup_target_changed"):
            _create(api, tmp_path, _FakeBackend(**{field: "sha256:" + "0" * 64}))


def test_archive_checksum_and_manifest_bind_exact_target_and_baseline(tmp_path: Path) -> None:
    api = _api()
    backend = _FakeBackend()
    final = _create(api, tmp_path, backend)
    archive = final / "archive.dump"
    manifest = json.loads((final / "manifest.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert manifest["target"]["identity_reference"] == REFERENCE
    assert manifest["baseline"]["schema_fingerprint"] == SCHEMA_FINGERPRINT
    assert manifest["baseline"]["data_fingerprint"] == DATA_FINGERPRINT
    assert manifest["archive"]["sha256"] == digest
    assert manifest["archive"]["size_bytes"] == archive.stat().st_size
    assert manifest["completion_status"] == "verified"
    assert manifest["restore_verification"] == "verified"
    serialized = json.dumps(manifest).casefold()
    assert EXPECTED_UUID not in serialized
    assert "password" not in serialized
    assert "postgresql://" not in serialized
    assert backend.calls.count("dump") == 1
    assert backend.calls.count("restore") == 1


def test_invalid_archive_is_not_finalized(tmp_path: Path) -> None:
    api = _api()
    staging = tmp_path / "backups"
    with pytest.raises(api.BackupProviderError, match="backup_archive_invalid"):
        _create(api, tmp_path, _FakeBackend(archive_valid=False))
    assert not any(
        path.is_dir() and not path.name.endswith(".partial") for path in staging.iterdir()
    )


def test_restore_verification_failure_is_not_finalized_and_is_redacted(tmp_path: Path) -> None:
    api = _api()
    backend = _FakeBackend(restore_error=True)
    with pytest.raises(
        api.BackupProviderError, match="backup_restore_verification_failed"
    ) as caught:
        _create(api, tmp_path, backend)
    assert "private connection detail" not in str(caught.value)
    assert list((tmp_path / "backups").glob("*.partial"))


def test_restore_fingerprint_mismatch_is_rejected(tmp_path: Path) -> None:
    api = _api()
    backend = _FakeBackend(restore_data_fingerprint="sha256:" + "c" * 64)
    with pytest.raises(api.BackupProviderError, match="backup_restore_mismatch"):
        _create(api, tmp_path, backend)


def test_restore_destination_must_be_separate_and_verified(tmp_path: Path) -> None:
    api = _api()
    for override in (
        {"restore_isolated": False},
        {"restore_database_name": "schemapilot_phase10i"},
    ):
        with pytest.raises(api.BackupProviderError, match="backup_restore_verification_failed"):
            _create(api, tmp_path, _FakeBackend(**override))


def test_identity_marker_must_be_unique_and_match_target(tmp_path: Path) -> None:
    api = _api()
    for override in ({"identity_marker_count": 0}, {"identity_marker_count": 2}):
        with pytest.raises(api.BackupProviderError, match="backup_target_identity_unverified"):
            _create(api, tmp_path, _FakeBackend(**override))


def test_backup_provider_never_accepts_execution_or_inspector_credential(tmp_path: Path) -> None:
    api = _api()
    for role in ("schemapilot_target_execution", "schemapilot_target_inspector"):
        with pytest.raises(api.BackupProviderError, match="backup_role_invalid"):
            _create(api, tmp_path, credential=_credential(api, role_name=role))


def test_existing_cli_confirmation_and_disabled_execution_guards_remain() -> None:
    source = CLI_SOURCE.read_text(encoding="utf-8")
    assert "--confirm-target-backup" in source
    assert "settings.target_execution_enabled" in source
    assert "settings.allow_app_migrations" in source
    assert "target_execution_enabled\n        or settings.allow_app_migrations" in source


def test_backup_destination_must_be_outside_repository(tmp_path: Path) -> None:
    api = _api()
    destination = REPO_ROOT / "backend" / ".phase10i-test-backup"
    with pytest.raises(api.BackupProviderError, match="backup_storage_invalid"):
        _create(api, tmp_path, destination=destination)
