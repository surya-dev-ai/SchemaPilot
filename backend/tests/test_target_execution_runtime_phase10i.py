"""Phase 10I trusted runtime construction tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.config import Settings
from app.services.target_execution_runtime import (
    TargetExecutionRuntimeConfigurationError,
    build_target_execution_runtime,
)
from sqlalchemy.engine import make_url

POSTGRES_IMAGE = "postgres:16-alpine@sha256:" + "a" * 64


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "auth_required": True,
        "oidc_metadata_url": "https://oidc.example.test/.well-known/openid-configuration",
        "oidc_client_id": "phase10i-runtime-test",
        "oidc_client_secret": "phase10i-runtime-test-client-secret",
        "oidc_redirect_uri": "http://localhost:8000/api/v1/auth/callback",
        "auth_session_secret": "phase10i-runtime-test-session-secret-long-enough-123",
        "target_execution_enabled": True,
        "target_execution_postgres_image_reference": POSTGRES_IMAGE,
        "allow_app_migrations": False,
        "target_inspection_enabled": True,
        "target_expected_identity_file": "C:/phase10i-test/target_identity",
        "target_database_url": "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:58869/schemapilot_phase10i_target",
        "app_database_url": "postgresql+psycopg://app@127.0.0.1:58869/schemapilot_phase10i_app",
        "demo_database_url": None,
        "sandbox_database_url": None,
    }
    values.update(overrides)
    return Settings(**values)


def test_runtime_factory_rejects_missing_target_configuration() -> None:
    settings = _settings(target_database_url=None)

    with pytest.raises(
        TargetExecutionRuntimeConfigurationError, match="target_configuration_missing"
    ):
        build_target_execution_runtime(settings)


def test_runtime_factory_rejects_disabled_execution_before_configuration_access() -> None:
    settings = _settings(target_execution_enabled=False, target_database_url=None)
    with pytest.raises(TargetExecutionRuntimeConfigurationError, match="target_execution_disabled"):
        build_target_execution_runtime(settings)


def test_execution_url_accepts_only_configured_private_target_dns() -> None:
    from app.services.target_execution_runtime import _parse_execution_url

    settings = _settings(
        target_execution_private_host="phase10i-target",
        target_expected_database_name="schemapilot_phase10i",
    )
    parsed = _parse_execution_url(
        "postgresql+psycopg://schemapilot_target_execution@phase10i-target:5432/"
        "schemapilot_phase10i",
        settings,
    )
    assert parsed.host == "phase10i-target"
    assert parsed.port == 5432

    with pytest.raises(
        TargetExecutionRuntimeConfigurationError,
        match="target_execution_configuration_invalid",
    ):
        _parse_execution_url(
            "postgresql+psycopg://schemapilot_target_execution@127.0.0.1:5436/"
            "schemapilot_phase10i",
            settings,
        )


def test_execution_url_rejects_unregistered_private_dns() -> None:
    from app.services.target_execution_runtime import _parse_execution_url

    with pytest.raises(
        TargetExecutionRuntimeConfigurationError,
        match="target_execution_configuration_invalid",
    ):
        _parse_execution_url(
            "postgresql+psycopg://schemapilot_target_execution@unexpected-target:5432/"
            "schemapilot_phase10i",
            _settings(
                target_execution_private_host="phase10i-target",
                target_expected_database_name="schemapilot_phase10i",
            ),
        )


def test_runtime_factory_rejects_unavailable_authentication() -> None:
    settings = _settings().model_copy(update={"authentication_available": False})
    with pytest.raises(
        TargetExecutionRuntimeConfigurationError, match="authentication_unavailable"
    ):
        build_target_execution_runtime(settings)


def test_runtime_factory_rejects_missing_execution_credential() -> None:
    settings = _settings(
        target_expected_identity_file="C:/phase10i-test/target_identity",
        target_execution_database_url="postgresql+psycopg://schemapilot_target_execution@127.0.0.1:58869/schemapilot_phase10i_target",
        target_execution_password_file=None,
    )

    with pytest.raises(
        TargetExecutionRuntimeConfigurationError, match="execution_credentials_unavailable"
    ):
        build_target_execution_runtime(settings)


def test_runtime_factory_requires_independent_backup_credential_and_reference() -> None:
    settings = _settings(
        target_execution_database_url="postgresql+psycopg://schemapilot_target_execution@127.0.0.1:58869/schemapilot_phase10i_target",
        target_execution_password_file="C:/phase10i-test/execution_password",
        target_execution_target_reference=None,
        target_execution_backup_runtime_file=None,
        target_execution_backup_destination=None,
    )

    with pytest.raises(TargetExecutionRuntimeConfigurationError):
        build_target_execution_runtime(settings)


def test_runtime_factory_is_not_a_request_data_interface() -> None:
    settings = _settings()

    with pytest.raises(TypeError):
        build_target_execution_runtime(
            settings,
            database_url="postgresql://untrusted.invalid/db",
            sql="DROP TABLE products",
        )


def test_runtime_factory_rejects_invalid_opaque_target_reference() -> None:
    settings = _settings(
        target_execution_database_url="postgresql+psycopg://schemapilot_target_execution@127.0.0.1:58869/schemapilot_phase10i_target",
        target_execution_password_file="C:/phase10i-test/execution_password",
        target_inspector_password_file="C:/phase10i-test/inspector_password",
        target_execution_backup_runtime_file="C:/phase10i-test/runtime.json",
        target_execution_backup_destination="C:/phase10i-test/backups",
        target_execution_target_reference="private-uuid-derived-reference",
    )
    with pytest.raises(TargetExecutionRuntimeConfigurationError, match="target_reference_invalid"):
        build_target_execution_runtime(settings)


def test_runtime_factory_refuses_enabled_application_migrations() -> None:
    settings = _settings(allow_app_migrations=True)
    with pytest.raises(
        TargetExecutionRuntimeConfigurationError,
        match="application_migrations_must_remain_disabled",
    ):
        build_target_execution_runtime(settings)


def test_runtime_factory_rejects_target_alias_before_opening_connections() -> None:
    settings = _settings(
        target_database_url="postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:58869/schemapilot_phase10i_target",
        target_inspector_password_file="C:/phase10i-test/inspector_password",
        target_expected_identity_file="C:/phase10i-test/target_identity",
        target_expected_port=58869,
        target_expected_database_name="schemapilot_phase10i_target",
        target_execution_database_url="postgresql+psycopg://schemapilot_target_execution@127.0.0.1:58869/schemapilot_phase10i_target",
        target_execution_password_file="C:/phase10i-test/execution_password",
        target_execution_target_reference="target_phase10i_test_reference_01",
        target_execution_backup_runtime_file="C:/phase10i-test/runtime.json",
        target_execution_backup_destination="C:/phase10i-test/backups",
        app_database_url="postgresql+psycopg://app@127.0.0.1:58869/schemapilot_phase10i_target",
    )
    with pytest.raises(
        TargetExecutionRuntimeConfigurationError, match="target_endpoint_alias_rejected"
    ):
        build_target_execution_runtime(settings)


def test_app_runtime_registration_is_instance_scoped_and_opt_in() -> None:
    from app.main import create_app

    created: list[object] = []

    def factory(_settings: Settings) -> object:
        value = object()
        created.append(value)
        return value

    disabled = create_app(
        _settings(target_execution_enabled=False), execution_runtime_factory=factory
    )
    assert disabled.state.target_execution_runtime is None
    assert created == []

    enabled_settings = _settings(target_execution_enabled=True)
    first = create_app(enabled_settings, execution_runtime_factory=factory)
    second = create_app(enabled_settings, execution_runtime_factory=factory)
    assert first.state.target_execution_runtime is created[0]
    assert second.state.target_execution_runtime is created[1]
    assert first.state.target_execution_runtime is not second.state.target_execution_runtime


def test_app_runtime_configuration_failure_is_stored_as_safe_code() -> None:
    from app.main import create_app

    def factory(_settings: Settings) -> object:
        raise TargetExecutionRuntimeConfigurationError("target_reference_invalid")

    app = create_app(_settings(target_execution_enabled=True), execution_runtime_factory=factory)
    assert app.state.target_execution_runtime is None
    assert app.state.target_execution_runtime_error == "target_reference_invalid"


def test_factory_constructs_separate_server_runtime_with_synthetic_target(tmp_path: Path) -> None:
    import json
    from types import SimpleNamespace

    from app.services.target_execution_runtime import build_target_execution_runtime

    reference = "target_phase10i_runtime_factory_test_01"
    identity = "43d72a79-05f0-49ae-bc90-ef498358acb9"
    target_database = "schemapilot_phase10i_runtime_target"
    repo = tmp_path / "repo"
    repo.mkdir()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    execution_password_file = tmp_path / "execution.secret"
    execution_password_file.write_text("ExecSecretNotPrinted_1234567890abc", encoding="ascii")
    inspector_password_file = tmp_path / "inspector.secret"
    inspector_password_file.write_text("InspectSecretNotPrinted_1234567890", encoding="ascii")

    runtime_values = {
        "source_container": "schemapilot-phase10i-exec-source",
        "source_container_id": "1" * 64,
        "source_data_volume": "schemapilot_phase10i_exec_source_data",
        "source_secret_volume": "schemapilot_phase10i_exec_source_secrets",
        "utility_container": "schemapilot-phase10i-exec-tools",
        "utility_container_id": "2" * 64,
        "backup_secret_volume": "schemapilot_phase10i_exec_backup_secrets",
        "internal_network": "schemapilot-phase10i-exec-net",
        "restore_container": "schemapilot-phase10i-exec-restore",
        "restore_container_id": "3" * 64,
        "restore_data_volume": "schemapilot_phase10i_exec_restore_data",
        "restore_secret_volume": "schemapilot_phase10i_exec_restore_secrets",
        "bootstrap_secret_volume": "schemapilot_phase10i_exec_bootstrap_secrets",
        "source_database_name": target_database,
        "target_reference": reference,
        "source_host_port": 58869,
        "postgres_image_reference": POSTGRES_IMAGE,
    }
    runtime_file = tmp_path / "backup-runtime.json"
    runtime_file.write_text(json.dumps(runtime_values), encoding="utf-8")

    settings = _settings(
        target_database_url=(
            "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:58869/" + target_database
        ),
        target_expected_database_name=target_database,
        target_expected_port=58869,
        target_expected_logical_name=target_database,
        target_expected_identity_file=str(tmp_path / "identity.expected"),
        target_inspector_password_file=str(inspector_password_file),
        target_execution_database_url=(
            "postgresql+psycopg://schemapilot_target_execution@127.0.0.1:58869/" + target_database
        ),
        target_execution_password_file=str(execution_password_file),
        target_execution_target_reference=reference,
        target_execution_backup_runtime_file=str(runtime_file),
        target_execution_backup_destination=str(backup_dir),
        target_execution_postgres_image_reference=POSTGRES_IMAGE,
        app_database_url=None,
    )
    with pytest.raises(
        TargetExecutionRuntimeConfigurationError,
        match="backup_runtime_invalid",
    ):
        build_target_execution_runtime(
            settings.model_copy(
                update={
                    "target_execution_postgres_image_reference": (
                        "postgres:16-alpine@sha256:" + "b" * 64
                    )
                }
            ),
            repository_root=repo,
        )

    schema_fingerprint = "sha256:" + "a" * 64
    data_fingerprint = "sha256:" + "b" * 64
    baseline = SimpleNamespace(
        installation_uuid=identity,
        target_reference=reference,
        database_name=target_database,
        logical_target_name=target_database,
        identity_marker_count=1,
        postgresql_version="16.15",
        schema_fingerprint=schema_fingerprint,
        data_fingerprint=data_fingerprint,
    )
    inspected = {
        "verified": True,
        "inspection_read_only": True,
        "database_name": target_database,
        "postgresql_version": "16.15",
        "logical_target_name": target_database,
        "schema": SimpleNamespace(fingerprint=schema_fingerprint),
    }

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            class Result:
                @staticmethod
                def one():
                    return (
                        (target_database, "schemapilot_target_execution", 160015)
                        + (False,) * 5
                        + (True,) * 8
                    )

            return Result()

    class FakeEngine:
        def connect(self):
            return FakeConnection()

        def dispose(self):
            pass

    class FakeBackupBackend:
        @staticmethod
        def validate_backup_credential(_target, credential):
            assert credential.role_name == "schemapilot_target_backup"
            return True

        @staticmethod
        def capture_target(_target, _credential):
            return baseline

    def engine_factory(url, **_kwargs):
        assert make_url(url).password == "ExecSecretNotPrinted_1234567890abc"
        return FakeEngine()

    runtime = build_target_execution_runtime(
        settings,
        repository_root=repo,
        inspector=lambda _settings: inspected,
        target_configuration=lambda _settings: SimpleNamespace(expected_identity=identity),
        backend_factory=lambda _runtime: FakeBackupBackend(),
        engine_factory=engine_factory,
        storage_preflight=lambda *_args, **_kwargs: None,
    )

    assert runtime.target.target_reference == reference
    assert runtime.backup_credential.role_name == "schemapilot_target_backup"
    assert runtime.execution_engine is not None
    assert runtime.inspect_target().data_fingerprint == data_fingerprint
    assert identity not in repr(runtime)
    assert "ExecSecretNotPrinted" not in repr(runtime)


def test_factory_constructs_worker_runtime_with_synthetic_target(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.services.target_backup_worker_client import WorkerPostgresBackupBackend
    from app.services.target_execution_runtime import build_target_execution_runtime

    reference = "target_phase10i_worker_runtime_test_01"
    identity = "54d72a79-05f0-49ae-bc90-ef498358acb0"
    target_database = "schemapilot_phase10i_runtime_target"
    repo = tmp_path / "repo"
    repo.mkdir()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    execution_password_file = tmp_path / "execution.secret"
    execution_password_file.write_text("ExecSecretNotPrinted_1234567890abc", encoding="ascii")
    inspector_password_file = tmp_path / "inspector.secret"
    inspector_password_file.write_text("InspectSecretNotPrinted_1234567890", encoding="ascii")

    settings = _settings(
        target_execution_target_reference=reference,
        target_database_url=f"postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:58869/{target_database}",
        target_inspector_password_file=str(inspector_password_file),
        target_expected_identity_file=str(tmp_path / "expected_identity"),
        target_expected_database_name=target_database,
        target_expected_port=58869,
        target_execution_database_url=f"postgresql+psycopg://schemapilot_target_execution@127.0.0.1:58869/{target_database}",
        target_execution_password_file=str(execution_password_file),
        target_execution_backup_runtime_file=None,
        target_execution_postgres_image_reference=None,
        target_execution_backup_destination=None,
        backup_worker_url="http://phase10i-backup-worker:9100",
        restore_worker_url="http://phase10i-restore-worker:9200",
        api_backup_directory=str(backup_dir),
    )

    schema_fingerprint = "sha256:" + "1" * 64
    data_fingerprint = "sha256:" + "2" * 64
    baseline = SimpleNamespace(
        installation_uuid=identity,
        target_reference=reference,
        database_name=target_database,
        logical_target_name=target_database,
        identity_marker_count=1,
        postgresql_version="16.15",
        schema_fingerprint=schema_fingerprint,
        data_fingerprint=data_fingerprint,
    )
    inspected = {
        "verified": True,
        "inspection_read_only": True,
        "database_name": target_database,
        "postgresql_version": "16.15",
        "logical_target_name": target_database,
        "schema": SimpleNamespace(fingerprint=schema_fingerprint),
    }

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            class Result:
                @staticmethod
                def one():
                    return (
                        (target_database, "schemapilot_target_execution", 160015)
                        + (False,) * 5
                        + (True,) * 8
                    )

            return Result()

    class FakeEngine:
        def connect(self):
            return FakeConnection()

        def dispose(self):
            pass

    class FakeBackupBackend(WorkerPostgresBackupBackend):
        def __init__(self):
            super().__init__(
                backup_worker_url="http://phase10i-backup-worker:9100",
                restore_worker_url="http://phase10i-restore-worker:9200",
            )

        def validate_backup_credential(self, _target, credential):
            assert credential.role_name == "schemapilot_target_backup"
            return True

        def capture_target(self, _target, _credential):
            return baseline

    def engine_factory(url, **_kwargs):
        assert make_url(url).password == "ExecSecretNotPrinted_1234567890abc"
        return FakeEngine()

    runtime = build_target_execution_runtime(
        settings,
        repository_root=repo,
        inspector=lambda _settings: inspected,
        target_configuration=lambda _settings: SimpleNamespace(expected_identity=identity),
        backend_factory=lambda _runtime: FakeBackupBackend(),
        engine_factory=engine_factory,
        storage_preflight=lambda *_args, **_kwargs: None,
    )

    assert runtime.target.target_reference == reference
    assert runtime.backup_credential.role_name == "schemapilot_target_backup"
    assert runtime.execution_engine is not None
    assert runtime.inspect_target().data_fingerprint == data_fingerprint
    assert identity not in repr(runtime)
    assert "ExecSecretNotPrinted" not in repr(runtime)

