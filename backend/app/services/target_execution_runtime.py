"""Trusted, per-application Phase 10I runtime construction.

Configuration is operator supplied and server side. The factory opens only the
explicit Phase 10I disposable PostgreSQL target and fails closed on missing or
incompatible identity, credentials, resource metadata, or privileges.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from app.core.config import Settings
from app.services.target_backup import preflight_backup_directory
from app.services.target_backup_postgres import DockerBackupRuntime, DockerPostgresBackupBackend
from app.services.target_backup_provider import (
    BACKUP_ROLE,
    BackupCredentialRef,
    BackupProviderError,
    TargetBackupProvider,
    ValidatedBackupTarget,
)
from app.services.target_execution_service import TargetExecutionRuntime, TargetSnapshot
from app.services.target_inspector import (
    TargetInspectionError,
    inspect_target,
    validate_target_configuration,
)
from app.services.target_reference import TARGET_REFERENCE_PATTERN as _TARGET_REFERENCE

_PASSWORD = re.compile(r"^[A-Za-z0-9_+=/-]{32,256}$")
_RUNTIME_FIELDS = frozenset(DockerBackupRuntime.__dataclass_fields__)


class TargetExecutionRuntimeConfigurationError(RuntimeError):
    """Safe, stable configuration error code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def build_target_execution_runtime(
    settings: Settings,
    *,
    repository_root: Path | None = None,
    inspector: Callable[[Settings], dict[str, Any]] = inspect_target,
    target_configuration: Callable[[Settings], Any] = validate_target_configuration,
    backend_factory: Callable[[DockerBackupRuntime], Any] | None = None,
    engine_factory: Callable[..., Engine] = create_engine,
    storage_preflight: Callable[[Path, Path], None] | None = None,
) -> TargetExecutionRuntime:
    """Build an immutable app-instance runtime from protected operator settings.

    Dependency arguments exist for isolated unit tests. They are never populated
    from an HTTP request; normal application boot uses the defaults.
    """

    root = (repository_root or Path(__file__).resolve().parents[3]).resolve()
    if not settings.target_execution_enabled:
        raise TargetExecutionRuntimeConfigurationError("target_execution_disabled")
    if not settings.authentication_available:
        raise TargetExecutionRuntimeConfigurationError("authentication_unavailable")
    if settings.allow_app_migrations:
        raise TargetExecutionRuntimeConfigurationError(
            "application_migrations_must_remain_disabled"
        )
    if not all(
        isinstance(item, str) and item.strip()
        for item in (settings.target_database_url, settings.target_expected_identity_file)
    ):
        raise TargetExecutionRuntimeConfigurationError("target_configuration_missing")
    if (
        not settings.target_execution_database_url
        or not settings.target_execution_database_url.strip()
    ):
        raise TargetExecutionRuntimeConfigurationError("execution_credentials_unavailable")
    if (
        not settings.target_execution_password_file
        or not settings.target_execution_password_file.strip()
    ):
        raise TargetExecutionRuntimeConfigurationError("execution_credentials_unavailable")
    worker_mode = bool(
        getattr(settings, "backup_worker_url", None)
        and getattr(settings, "restore_worker_url", None)
    )
    backup_runtime: DockerBackupRuntime | None = None
    if worker_mode:
        if not all(
            isinstance(item, str) and item.strip()
            for item in (
                settings.target_inspector_password_file,
                settings.target_execution_target_reference,
            )
        ) or not (
            settings.target_execution_backup_destination
            or getattr(settings, "api_backup_directory", None)
        ):
            raise TargetExecutionRuntimeConfigurationError("target_execution_configuration_missing")
        destination_raw = (
            settings.target_execution_backup_destination
            or getattr(settings, "api_backup_directory", None)
        )
    else:
        if not all(
            isinstance(item, str) and item.strip()
            for item in (
                settings.target_inspector_password_file,
                settings.target_execution_target_reference,
                settings.target_execution_backup_runtime_file,
                settings.target_execution_backup_destination,
                settings.target_execution_postgres_image_reference,
            )
        ):
            raise TargetExecutionRuntimeConfigurationError("target_execution_configuration_missing")
        destination_raw = settings.target_execution_backup_destination
    reference = settings.target_execution_target_reference or ""
    if not _TARGET_REFERENCE.fullmatch(reference):
        raise TargetExecutionRuntimeConfigurationError("target_reference_invalid")
    target_url = _parse_target_url(settings.target_database_url, settings)
    execution_url = _parse_execution_url(settings.target_execution_database_url, settings)
    if _endpoint(target_url) != _endpoint(execution_url):
        raise TargetExecutionRuntimeConfigurationError("target_endpoint_mismatch")
    _reject_protected_aliases(settings, execution_url)

    exec_password_path = _external_file(settings.target_execution_password_file, root)
    inspector_password_path = _external_file(settings.target_inspector_password_file, root)
    if exec_password_path == inspector_password_path:
        raise TargetExecutionRuntimeConfigurationError("execution_credentials_not_separate")
    exec_password = _read_secret(exec_password_path, "execution_credentials_unavailable")

    if not worker_mode:
        runtime_path = _external_file(settings.target_execution_backup_runtime_file, root)
        runtime_data = _read_runtime_json(runtime_path)
        if runtime_data.get("target_reference") != reference:
            raise TargetExecutionRuntimeConfigurationError("target_reference_mismatch")
        if runtime_data.get("source_database_name") != execution_url.database:
            raise TargetExecutionRuntimeConfigurationError("target_runtime_mismatch")
        private_network = _private_target_host(settings) is not None
        if private_network:
            if runtime_data.get("source_host_port") is not None:
                raise TargetExecutionRuntimeConfigurationError("target_runtime_mismatch")
        elif runtime_data.get("source_host_port") != execution_url.port:
            raise TargetExecutionRuntimeConfigurationError("target_runtime_mismatch")
        if (
            runtime_data.get("postgres_image_reference")
            != settings.target_execution_postgres_image_reference
        ):
            raise TargetExecutionRuntimeConfigurationError("backup_runtime_invalid")
        _require_phase10i_resource_names(runtime_data)
        try:
            backup_runtime = DockerBackupRuntime(**runtime_data)
        except (TypeError, ValueError):
            raise TargetExecutionRuntimeConfigurationError("backup_runtime_invalid") from None

    destination = Path(destination_raw).resolve(strict=True)
    if not destination.is_dir() or destination == root or root in destination.parents:
        raise TargetExecutionRuntimeConfigurationError("backup_storage_invalid")
    try:
        if storage_preflight is not None:
            storage_preflight(destination, root)
        elif os.name == "nt":
            preflight_backup_directory(destination, repository_root=root)
        else:
            if destination.stat().st_mode & 0o077:
                raise TargetExecutionRuntimeConfigurationError("backup_storage_invalid")
            probe = destination / f".runtime-probe-{uuid.uuid4().hex}"
            probe.write_bytes(b"probe")
            probe.unlink()
    except Exception:
        raise TargetExecutionRuntimeConfigurationError("backup_storage_invalid") from None

    try:
        inspector_config = target_configuration(settings)
        initial_inspection = inspector(settings)
    except TargetInspectionError as exc:
        raise TargetExecutionRuntimeConfigurationError(exc.code) from None
    except Exception:
        raise TargetExecutionRuntimeConfigurationError("target_identity_unavailable") from None
    if (
        initial_inspection.get("verified") is not True
        or initial_inspection.get("inspection_read_only") is not True
        or initial_inspection.get("database_name") != execution_url.database
        or str(initial_inspection.get("postgresql_version", "")).split(".", 1)[0] != "16"
        or initial_inspection.get("logical_target_name") != execution_url.database
    ):
        raise TargetExecutionRuntimeConfigurationError("target_identity_rejected")

    if backend_factory is not None:
        backend = backend_factory(backup_runtime)
    elif worker_mode:
        from app.services.target_backup_worker_client import WorkerPostgresBackupBackend

        backend = WorkerPostgresBackupBackend(
            backup_worker_url=settings.backup_worker_url or "http://phase10i-backup-worker:9100",
            restore_worker_url=settings.restore_worker_url or "http://phase10i-restore-worker:9200",
        )
    else:
        backend = DockerPostgresBackupBackend(
            runtime=backup_runtime,
            docker_context="desktop-linux",
        )
    backup_credential = BackupCredentialRef(
        role_name=BACKUP_ROLE,
        secret_source="target_backup_password",
    )
    backup_provider = TargetBackupProvider(backend=backend, repository_root=root)
    try:
        # The provisional descriptor is used only for read-only credential and
        # identity checks; it is replaced with a descriptor bound to observed
        # identity and baseline evidence before being returned.
        provisional = ValidatedBackupTarget.from_verified_target(
            target_reference=reference,
            database_name=execution_url.database or "",
            expected_installation_uuid=inspector_config.expected_identity,
            postgresql_major_version=16,
            baseline_schema_fingerprint="sha256:" + "0" * 64,
            baseline_data_fingerprint="sha256:" + "0" * 64,
            verified_installation_uuid=inspector_config.expected_identity,
            verified_database_name=execution_url.database or "",
            verified_postgresql_version=str(initial_inspection["postgresql_version"]),
            connection_descriptor=backup_runtime,
        )
        if backend.validate_backup_credential(provisional, backup_credential) is not True:
            raise TargetExecutionRuntimeConfigurationError("backup_credentials_unavailable")
        baseline = backend.capture_target(provisional, backup_credential)
    except TargetExecutionRuntimeConfigurationError:
        raise
    except BackupProviderError as exc:
        raise TargetExecutionRuntimeConfigurationError(str(exc)) from None
    except Exception:
        raise TargetExecutionRuntimeConfigurationError("target_identity_unavailable") from None

    expected_identity = inspector_config.expected_identity
    try:
        observed_identity = str(uuid.UUID(baseline.installation_uuid))
        uuid_matches = hmac.compare_digest(observed_identity, expected_identity)
    except (AttributeError, TypeError, ValueError):
        uuid_matches = False
    if not (
        uuid_matches
        and baseline.target_reference == reference
        and baseline.database_name == execution_url.database
        and baseline.logical_target_name == execution_url.database
        and baseline.identity_marker_count == 1
        and str(baseline.postgresql_version).split(".", 1)[0] == "16"
    ):
        raise TargetExecutionRuntimeConfigurationError("target_identity_rejected")

    target = ValidatedBackupTarget.from_verified_target(
        target_reference=reference,
        database_name=execution_url.database or "",
        expected_installation_uuid=expected_identity,
        postgresql_major_version=16,
        baseline_schema_fingerprint=baseline.schema_fingerprint,
        baseline_data_fingerprint=baseline.data_fingerprint,
        verified_installation_uuid=baseline.installation_uuid,
        verified_database_name=baseline.database_name,
        verified_postgresql_version=baseline.postgresql_version,
        connection_descriptor=backup_runtime,
    )

    execution_engine: Engine | None = None
    try:
        execution_engine = engine_factory(
            execution_url.set(password=exec_password),
            pool_pre_ping=True,
            pool_size=1,
            max_overflow=0,
            hide_parameters=True,
            connect_args={"connect_timeout": 5},
        )
        _verify_execution_privileges(execution_engine)
    except TargetExecutionRuntimeConfigurationError:
        if execution_engine is not None:
            execution_engine.dispose()
        raise
    except Exception:
        if execution_engine is not None:
            execution_engine.dispose()
        raise TargetExecutionRuntimeConfigurationError("execution_role_invalid") from None

    def inspect_live_target() -> TargetSnapshot:
        try:
            current = inspector(settings)
            captured = backend.capture_target(target, backup_credential)
            if (
                current.get("verified") is not True
                or current.get("database_name") != target.database_name
                or current.get("logical_target_name") != target.database_name
            ):
                raise ValueError
            return TargetSnapshot(
                installation_uuid=str(captured.installation_uuid),
                target_reference=reference,
                database_name=str(captured.database_name),
                postgresql_version=str(captured.postgresql_version),
                schema_fingerprint=str(captured.schema_fingerprint),
                data_fingerprint=str(captured.data_fingerprint),
                approved_schema_fingerprint=str(current["schema"].fingerprint),
                endpoint_host=target_url.host or "",
                endpoint_port=target_url.port or 5432,
            )
        except Exception:
            raise TargetExecutionRuntimeConfigurationError("target_identity_unavailable") from None

    return TargetExecutionRuntime(
        target=target,
        backup_provider=backup_provider,
        backup_credential=backup_credential,
        backup_destination=destination,
        execution_engine=execution_engine,
        expected_host=execution_url.host or "",
        expected_port=execution_url.port or 5432,
        approved_schema_fingerprint=str(initial_inspection["schema"].fingerprint),
        inspect_target=inspect_live_target,
    )


def _parse_target_url(raw: str | None, settings: Settings) -> Any:
    try:
        value = make_url(raw or "")
        private_host = _private_target_host(settings)
        private_endpoint = (
            private_host is not None
            and value.host == private_host
            and value.port == 5432
            and (value.database or "").casefold().startswith("schemapilot_phase10i")
        )
        if (
            value.drivername != "postgresql+psycopg"
            or value.password is not None
            or value.username != settings.target_expected_inspector_role
            or value.database != settings.target_expected_database_name
            or not (
                value.host in {"127.0.0.1", "localhost", "::1"}
                and value.port == settings.target_expected_port
                or private_endpoint
            )
            or value.query
        ):
            raise ValueError
        return value
    except Exception:
        raise TargetExecutionRuntimeConfigurationError("target_configuration_invalid") from None


def _parse_execution_url(raw: str | None, settings: Settings) -> Any:
    try:
        value = make_url(raw or "")
        private_host = _private_target_host(settings)
        private_endpoint = (
            private_host is not None
            and value.host == private_host
            and value.port == 5432
            and (value.database or "").casefold().startswith("schemapilot_phase10i")
        )
        if (
            value.drivername != "postgresql+psycopg"
            or value.password is not None
            or value.username != "schemapilot_target_execution"
            or not (value.database or "").casefold().startswith("schemapilot_phase10i")
            or not (value.host in {"127.0.0.1", "localhost", "::1"} or private_endpoint)
            or value.port is None
            or value.port == 5436
            or value.query
        ):
            raise ValueError
        return value
    except Exception:
        raise TargetExecutionRuntimeConfigurationError(
            "target_execution_configuration_invalid"
        ) from None


def _private_target_host(settings: Settings) -> str | None:
    host = settings.target_execution_private_host
    if (
        not settings.target_execution_enabled
        or not isinstance(host, str)
        or not re.fullmatch(r"phase10i-target", host)
    ):
        return None
    return host


def _endpoint(url: Any) -> tuple[str, int, str]:
    host = (url.host or "").casefold().strip("[]")
    if host in {"localhost", "127.0.0.1", "::1"}:
        host = "loopback"
    return host, url.port or 5432, (url.database or "").casefold()


def _reject_protected_aliases(settings: Settings, execution_url: Any) -> None:
    current = _endpoint(execution_url)
    private_hosts = {"phase10i-target", "phase10i-app-db"}
    for name in ("app_database_url", "demo_database_url", "sandbox_database_url"):
        raw = getattr(settings, name, None)
        if raw:
            try:
                protected_url = make_url(raw)
                protected_endpoint = _endpoint(protected_url)
                if protected_endpoint == current:
                    raise ValueError
                if (
                    current[0] in private_hosts
                    and protected_endpoint[0] in private_hosts
                    and current[1] == protected_endpoint[1]
                ):
                    continue
                current_host = (execution_url.host or "").casefold()
                protected_host = (protected_url.host or "").casefold()
                current_is_dns = current_host not in {"127.0.0.1", "localhost", "::1"}
                protected_is_dns = protected_host not in {"127.0.0.1", "localhost", "::1"}
                if (
                    current[1] == protected_endpoint[1]
                    and (current_is_dns or protected_is_dns)
                    and current_host != protected_host
                ):
                    raise ValueError
            except Exception:
                raise TargetExecutionRuntimeConfigurationError(
                    "target_endpoint_alias_rejected"
                ) from None


def _external_file(value: str | None, repository_root: Path) -> Path:
    if not value:
        raise TargetExecutionRuntimeConfigurationError("target_execution_configuration_missing")
    try:
        path = Path(value).resolve(strict=True)
        if repository_root == path or repository_root in path.parents or not path.is_file():
            raise ValueError
        return path
    except Exception:
        raise TargetExecutionRuntimeConfigurationError(
            "target_execution_configuration_missing"
        ) from None


def _read_secret(path: Path, error_code: str) -> str:
    try:
        content = path.read_bytes()
        value = content.decode("ascii")
        if not _PASSWORD.fullmatch(value):
            raise ValueError
        return value
    except (OSError, UnicodeError, ValueError):
        raise TargetExecutionRuntimeConfigurationError(error_code) from None


def _read_runtime_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data) != _RUNTIME_FIELDS:
            raise ValueError
        return data
    except (OSError, ValueError, TypeError):
        raise TargetExecutionRuntimeConfigurationError("backup_runtime_invalid") from None


def _require_phase10i_resource_names(data: dict[str, Any]) -> None:
    if (
        not str(data.get("source_container", "")).startswith("schemapilot-phase10i-exec-")
        or not str(data.get("utility_container", "")).startswith("schemapilot-phase10i-exec-")
        or not str(data.get("restore_container", "")).startswith("schemapilot-phase10i-exec-")
        or not str(data.get("internal_network", "")).startswith("schemapilot-phase10i-exec-")
        or any(
            not str(data.get(key, "")).startswith("schemapilot_phase10i_exec_")
            for key in (
                "source_data_volume",
                "source_secret_volume",
                "backup_secret_volume",
                "restore_data_volume",
                "restore_secret_volume",
                "bootstrap_secret_volume",
            )
        )
    ):
        raise TargetExecutionRuntimeConfigurationError("backup_runtime_invalid")


def _verify_execution_privileges(engine: Engine) -> None:
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT current_database(), current_user, "
                    "current_setting('server_version_num')::integer, r.rolsuper, "
                    "r.rolcreatedb, r.rolcreaterole, r.rolreplication, r.rolbypassrls, "
                    "pg_has_role(current_user,'schemapilot_execution_executor','MEMBER'), "
                    "NOT pg_has_role(current_user,'schemapilot_execution_owner','MEMBER'), "
                    "has_function_privilege(current_user, "
                    "'schemapilot_execution.execute_approved_migration(jsonb,jsonb)','EXECUTE'), "
                    "NOT has_function_privilege(current_user, "
                    "'schemapilot_execution.execute_migration_operations(jsonb)','EXECUTE'), "
                    "NOT has_table_privilege(current_user, "
                    "'schemapilot_execution.execution_ledger','INSERT'), "
                    "NOT has_table_privilege(current_user, "
                    "'schemapilot_execution.execution_ledger','UPDATE'), "
                    "NOT has_table_privilege(current_user, "
                    "'schemapilot_execution.execution_ledger','DELETE'), "
                    "NOT has_database_privilege(current_user,current_database(),'CREATE')"
                    ") FROM pg_catalog.pg_roles r WHERE r.rolname=current_user"
                )
            ).one()
        if (
            row[0] == "schemapilot_target"
            or not str(row[0]).casefold().startswith("schemapilot_phase10i")
            or row[1] != "schemapilot_target_execution"
            or row[2] // 10000 != 16
            or any(bool(row[index]) for index in (3, 4, 5, 6, 7))
            or any(not bool(row[index]) for index in range(8, 16))
        ):
            raise ValueError
    except Exception:
        raise TargetExecutionRuntimeConfigurationError("execution_role_invalid") from None
