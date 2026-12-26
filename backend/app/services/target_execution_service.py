"""Server-side Phase 10I controlled execution orchestration.

The service accepts no SQL, target selector, or approval claims from a caller.
All external connections and the backup provider arrive through an explicitly
configured, trusted runtime object. Missing runtime configuration fails closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.schemas.workflow import WorkflowDetail
from app.services.auth import AuthenticatedPrincipal, has_configured_role
from app.services.migration_generator import ARTIFACTS_DIR
from app.services.sandbox_manager import SandboxRejected, load_verified_artifact
from app.services.target_backup_provider import (
    BackupCredentialRef,
    BackupProviderError,
    TargetBackupProvider,
    ValidatedBackupTarget,
)
from app.services.target_execution import (
    TargetExecutionPreflight,
    TargetExecutionRejected,
    assert_target_execution_allowed,
)
from app.services.target_execution_ownership import (
    BookstoreOwnershipReadiness,
    evaluate_bookstore_ownership_readiness,
    inspect_bookstore_ownership_readiness,
)
from app.services.target_inspector import TargetInspectionError
from app.services.workflow_store import (
    WorkflowStoreError,
    WorkflowStoreUnavailable,
    get_target_execution_context,
    report_checksum,
)


class ControlledExecutionError(RuntimeError):
    """Stable safe error code for a rejected or indeterminate execution."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class TargetSnapshot:
    installation_uuid: str
    target_reference: str
    database_name: str
    postgresql_version: str
    schema_fingerprint: str
    data_fingerprint: str
    approved_schema_fingerprint: str
    endpoint_host: str
    endpoint_port: int


@dataclass(frozen=True)
class TargetExecutionRuntime:
    """Trusted server wiring; never construct this from request data."""

    target: ValidatedBackupTarget
    backup_provider: TargetBackupProvider
    backup_credential: BackupCredentialRef
    backup_destination: Path
    execution_engine: Engine
    expected_host: str
    expected_port: int
    approved_schema_fingerprint: str
    inspect_target: Callable[[], TargetSnapshot]


@dataclass(frozen=True)
class ControlledExecutionResult:
    workflow_id: str
    migration_id: str
    status: str
    changed_operations: int
    ledger_id: int
    backup_id: str


def execute_approved_workflow(
    settings: Settings,
    workflow_id: str,
    principal: AuthenticatedPrincipal | None,
    runtime: TargetExecutionRuntime | None,
) -> ControlledExecutionResult:
    """Validate persisted authorization, make a fresh backup, execute atomically."""

    if not settings.target_execution_enabled:
        raise ControlledExecutionError("target_execution_disabled")
    if not settings.authentication_available:
        raise ControlledExecutionError("authentication_unavailable")
    if principal is None or principal.scheme.casefold() != "oidc":
        raise ControlledExecutionError("authentication_required")
    if not has_configured_role(settings, principal, "approver"):
        raise ControlledExecutionError("approver_required")
    if runtime is None:
        raise ControlledExecutionError("target_execution_unconfigured")

    try:
        context = get_target_execution_context(settings, workflow_id, principal=principal)
    except WorkflowStoreUnavailable:
        raise ControlledExecutionError("app_database_unavailable") from None
    except WorkflowStoreError as exc:
        raise ControlledExecutionError(exc.code) from None
    if context.evidence_error_code:
        raise ControlledExecutionError(context.evidence_error_code)

    workflow = context.workflow
    review = context.review_decision
    if review is None or review.decision != "approved":
        raise ControlledExecutionError("approval_required")
    if (
        review.workflow_id != workflow.id
        or review.migration_id != workflow.migration_id
        or review.workflow_state != "approved_for_target_setup"
        or review.artifact_checksum != workflow.artifact_checksum
        or review.report_checksum != workflow.report_checksum
        or review.evidence_fingerprint != workflow.evidence_fingerprint
        or workflow.report_stale
        or not workflow.eligible_for_review
    ):
        raise ControlledExecutionError("approval_evidence_mismatch")

    try:
        artifact = load_verified_artifact(ARTIFACTS_DIR, workflow.migration_id)
    except (SandboxRejected, OSError):
        raise ControlledExecutionError("artifact_integrity_failed") from None
    actual_report_checksum = report_checksum(workflow.report)
    if (
        artifact.migration_id != workflow.migration_id
        or artifact.source_id != workflow.source_id
        or artifact.checksum != workflow.artifact_checksum
        or workflow.report.migration_id != workflow.migration_id
        or workflow.report.artifact_checksum != workflow.artifact_checksum
        or actual_report_checksum != workflow.report_checksum
    ):
        raise ControlledExecutionError("artifact_or_report_mismatch")

    target = runtime.target
    approval = next(
        (
            item
            for item in workflow.approvals
            if item.target_identity == target.expected_installation_uuid
            and item.migration_id == workflow.migration_id
            and item.artifact_checksum == workflow.artifact_checksum
            and item.report_checksum == workflow.report_checksum
            and item.decision == "recorded"
        ),
        None,
    )
    if approval is None:
        raise ControlledExecutionError("target_approval_mismatch")
    if runtime.approved_schema_fingerprint != workflow.schema_fingerprint:
        raise ControlledExecutionError("target_baseline_mismatch")

    _validate_execution_endpoint(
        settings,
        runtime.execution_engine,
        target.database_name,
        expected_host=runtime.expected_host,
        expected_port=runtime.expected_port,
    )
    try:
        live_snapshot = runtime.inspect_target()
        _assert_snapshot(target, live_snapshot, runtime.expected_host, runtime.expected_port)
        if live_snapshot.approved_schema_fingerprint != workflow.schema_fingerprint:
            raise ControlledExecutionError("target_baseline_mismatch")
    except ControlledExecutionError:
        raise
    except Exception:
        raise ControlledExecutionError("target_identity_unavailable") from None
    # Ownership inspect uses the already-validated disposable execution engine
    # (schemapilot_phase10i*, never port 5436). SELECT-only; no ALTER OWNER.
    ownership = _inspect_bookstore_ownership_for_execution(runtime.execution_engine)
    preflight = _preflight(
        settings,
        workflow,
        review,
        approval,
        principal,
        target,
        ownership_readiness=ownership,
    )
    try:
        assert_target_execution_allowed(settings, preflight)
    except TargetExecutionRejected as exc:
        raise ControlledExecutionError(exc.code) from None

    try:
        backup_directory = runtime.backup_provider.create_backup(
            target=target,
            credential=runtime.backup_credential,
            destination=runtime.backup_destination,
        )
        backup = _verify_backup(backup_directory, target)
    except BackupProviderError as exc:
        code = str(exc)
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", code):
            code = "backup_verification_failed"
        raise ControlledExecutionError(code) from None
    except Exception:
        raise ControlledExecutionError("backup_verification_failed") from None

    # The backup operation can take time. Recheck identity and baseline directly
    # before entering the transaction so external changes fail closed.
    try:
        baseline = runtime.inspect_target()
        _assert_snapshot(target, baseline, runtime.expected_host, runtime.expected_port)
        if (
            baseline.schema_fingerprint != backup["schema_fingerprint"]
            or baseline.data_fingerprint != backup["data_fingerprint"]
            or baseline.approved_schema_fingerprint != workflow.schema_fingerprint
        ):
            raise ControlledExecutionError("target_baseline_changed")
    except TargetInspectionError:
        raise ControlledExecutionError("target_identity_rejected") from None
    except ControlledExecutionError:
        raise
    except Exception:
        raise ControlledExecutionError("target_identity_unavailable") from None

    operations = _typed_operations(workflow)
    binding = {
        "target_reference": target.target_reference,
        "workflow_id": workflow.id,
        "migration_id": workflow.migration_id,
        "artifact_checksum": workflow.artifact_checksum,
        "report_checksum": workflow.report_checksum,
        "evidence_fingerprint": workflow.evidence_fingerprint,
        "approval_decision_id": review.id,
        "approver_identity": review.reviewer_identity,
        "backup_id": backup["backup_id"],
        "backup_checksum": backup["checksum"],
        "baseline_schema_fingerprint": baseline.schema_fingerprint,
        "execution_identity": principal.identity,
        "postgres_version": baseline.postgresql_version,
    }
    try:
        with runtime.execution_engine.begin() as connection:
            identity = connection.execute(
                text(
                    "SELECT current_database(), current_user, "
                    "current_setting('server_version'), "
                    "inet_server_addr()::text, inet_server_port()"
                )
            ).one()
            driver_info = connection.connection.driver_connection.info
            connected_host = _canonical_host(str(driver_info.host or ""))
            expected_host = _canonical_host(runtime.expected_host)
            if (
                identity[0] != target.database_name
                or identity[2].split(".", 1)[0] != "16"
                or identity[3] is None
                or connected_host != expected_host
                or int(driver_info.port or 0) != runtime.expected_port
            ):
                raise ControlledExecutionError("target_identity_rejected")
            if identity[1] != "schemapilot_target_execution":
                raise ControlledExecutionError("execution_role_invalid")
            connection.execute(text("SET LOCAL ROLE schemapilot_execution_executor"))
            result = connection.execute(
                text(
                    "SELECT changed_count, ledger_id, resulting_schema_fingerprint "
                    "FROM schemapilot_execution.execute_approved_migration "
                    "(CAST(:operations AS jsonb), CAST(:binding AS jsonb))"
                ),
                {"operations": json.dumps(operations), "binding": json.dumps(binding)},
            ).one()
            changed_count = int(result[0])
            ledger_id = int(result[1])
            resulting_fingerprint = str(result[2])
            if changed_count != len(operations):
                raise ControlledExecutionError("execution_result_mismatch")
            _verify_execution_result(connection, operations, resulting_fingerprint)
        return ControlledExecutionResult(
            workflow_id=workflow.id,
            migration_id=workflow.migration_id,
            status="succeeded",
            changed_operations=changed_count,
            ledger_id=ledger_id,
            backup_id=backup["backup_id"],
        )
    except ControlledExecutionError:
        raise
    except SQLAlchemyError:
        # Never retry an outcome whose COMMIT result may be unknown. Phase 10J
        # will add a dedicated reconciliation workflow against the ledger.
        raise ControlledExecutionError("execution_failed_or_uncertain") from None


def _inspect_bookstore_ownership_for_execution(
    execution_engine: Engine,
) -> BookstoreOwnershipReadiness:
    """SELECT-only ownership readiness against the disposable execution engine.

    TODO(phase10k): HTTP GET target-execution-preflight must not open a target
    connection (evidence-only contract). Ownership is therefore informational /
    not_checked on that path. Populate readiness here only when the controlled
    execution path already has a validated ``execution_engine`` (phase10i*
    disposable binding; persistent 5436 is rejected by endpoint validation).
    """

    try:
        with execution_engine.connect() as connection:
            return inspect_bookstore_ownership_readiness(connection)
    except ControlledExecutionError:
        raise
    except Exception:
        return BookstoreOwnershipReadiness(
            status="not_ready",
            detail="bookstore ownership readiness inspection failed",
        )


def _preflight(
    settings: Settings,
    workflow: WorkflowDetail,
    review: Any,
    approval: Any,
    principal: AuthenticatedPrincipal,
    target: ValidatedBackupTarget,
    *,
    ownership_readiness: BookstoreOwnershipReadiness | None = None,
) -> TargetExecutionPreflight:
    report = workflow.report
    sandbox = report.sandbox
    snapshot = report.snapshot_recovery
    snapshot_ok = bool(
        snapshot
        and snapshot.backup_status == "verified"
        and snapshot.restore_status == "restore_verified"
        and snapshot.schema_match
        and snapshot.data_match
        and snapshot.baseline_schema_fingerprint == snapshot.restored_schema_fingerprint
        and snapshot.baseline_data_fingerprint == snapshot.restored_data_fingerprint
    )
    rollback_ok = bool(
        report.downgrade_executed is True
        and report.rollback_status == workflow.rollback_status
        and workflow.rollback_status in {"exact_restoration", "partial_restoration"}
    )
    # Without an execution connection, leave ownership not_checked so evidence
    # preflight stays informational when target_execution_enabled is false.
    ownership = ownership_readiness or evaluate_bookstore_ownership_readiness(None)
    return TargetExecutionPreflight(
        migration_id=workflow.migration_id,
        artifact_checksum=workflow.artifact_checksum,
        report_checksum=workflow.report_checksum,
        target_identity=target.expected_installation_uuid,
        schema_fingerprint=workflow.schema_fingerprint,
        rollback_status=workflow.rollback_status,
        eligible_for_review=workflow.eligible_for_review and report.eligible_for_review,
        report_stale=workflow.report_stale,
        policy_blocked=bool(report.blocking_reasons),
        missing_evidence=tuple(report.missing_evidence),
        not_run_checks=tuple(
            item.name for item in (sandbox.checks if sandbox else []) if item.status == "not_run"
        ),
        sandbox_upgrade_passed=bool(
            sandbox
            and sandbox.result == "passed"
            and sandbox.upgrade_applied
            and sandbox.migration_id == workflow.migration_id
            and sandbox.artifact_checksum == workflow.artifact_checksum
        ),
        approval_present=bool(review.decision == "approved" and approval.decision == "recorded"),
        approval_target_identity=approval.target_identity,
        approval_artifact_checksum=approval.artifact_checksum,
        approval_report_checksum=approval.report_checksum,
        authentication_available=settings.authentication_available,
        principal=principal,
        downgrade_verified=rollback_ok,
        checkpoint_recovery_verified=snapshot_ok,
        bookstore_ownership_status=ownership.status,
        bookstore_ownership_detail=ownership.detail,
    )


def _typed_operations(workflow: WorkflowDetail) -> list[dict[str, Any]]:
    operations: list[dict[str, Any]] = []
    index_names: set[str] = set()
    for item in workflow.report.operations:
        if item.destructive or not item.table:
            raise ControlledExecutionError("unsupported_migration_operation")
        op: dict[str, Any] = {"kind": item.kind, "table": item.table}
        if item.kind == "add_column":
            data_type = (item.data_type or "").upper()
            if data_type not in {
                "TEXT",
                "INTEGER",
                "BIGINT",
                "BOOLEAN",
                "TIMESTAMP WITH TIME ZONE",
            }:
                raise ControlledExecutionError("unsupported_migration_operation")
            if item.nullable is False or item.default is not None or not item.column:
                raise ControlledExecutionError("unsupported_migration_operation")
            op.update(column=item.column, data_type=data_type)
        elif item.kind == "add_index":
            if not item.index_columns:
                raise ControlledExecutionError("unsupported_migration_operation")
            safe_id = re.sub(r"[^a-z0-9_]", "_", item.id.casefold()).strip("_")
            if not safe_id:
                raise ControlledExecutionError("unsupported_migration_operation")
            index_name = f"sp_{safe_id}"[:63]
            if index_name in index_names:
                raise ControlledExecutionError("unsupported_migration_operation")
            index_names.add(index_name)
            op.update(index_name=index_name, columns=item.index_columns)
        elif item.kind == "rename_column":
            if not item.column or not item.new_name:
                raise ControlledExecutionError("unsupported_migration_operation")
            op.update(old_name=item.column, new_name=item.new_name)
        elif item.kind == "rename_table":
            if not item.new_name:
                raise ControlledExecutionError("unsupported_migration_operation")
            op.update(new_name=item.new_name)
        else:
            raise ControlledExecutionError("unsupported_migration_operation")
        operations.append(op)
    if not operations:
        raise ControlledExecutionError("unsupported_migration_operation")
    return operations


def _verify_execution_result(
    connection: Any,
    operations: list[dict[str, Any]],
    expected_fingerprint: str,
) -> None:
    observed = str(
        connection.execute(
            text("SELECT schemapilot_execution.execution_schema_fingerprint()")
        ).scalar_one()
    )
    if observed != expected_fingerprint:
        raise ControlledExecutionError("execution_result_mismatch")
    for operation in operations:
        kind = operation["kind"]
        if kind == "add_column":
            exists = connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid=a.attrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:table "
                    "AND a.attname=:column AND a.attnum>0 AND NOT a.attisdropped "
                    "AND lower(pg_catalog.format_type(a.atttypid,a.atttypmod))=:data_type)"
                ),
                {
                    "table": operation["table"],
                    "column": operation["column"],
                    "data_type": operation["data_type"].casefold(),
                },
            ).scalar_one()
        elif kind == "add_index":
            exists = connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:index_name AND c.relkind='i')"
                ),
                {"index_name": operation["index_name"]},
            ).scalar_one()
        elif kind == "rename_column":
            exists = connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid=a.attrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:table "
                    "AND a.attname=:new_name AND a.attnum>0 AND NOT a.attisdropped) "
                    "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a "
                    "JOIN pg_catalog.pg_class c ON c.oid=a.attrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:table "
                    "AND a.attname=:old_name AND a.attnum>0 AND NOT a.attisdropped)"
                ),
                {
                    "table": operation["table"],
                    "old_name": operation["old_name"],
                    "new_name": operation["new_name"],
                },
            ).scalar_one()
        elif kind == "rename_table":
            exists = connection.execute(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:new_name "
                    "AND c.relkind IN ('r','p')) "
                    "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='bookstore' AND c.relname=:old_name "
                    "AND c.relkind IN ('r','p'))"
                ),
                {"old_name": operation["table"], "new_name": operation["new_name"]},
            ).scalar_one()
        else:
            exists = False
        if not exists:
            raise ControlledExecutionError("execution_result_mismatch")


def _assert_snapshot(
    target: ValidatedBackupTarget,
    snapshot: TargetSnapshot,
    expected_host: str,
    expected_port: int,
) -> None:
    try:
        matches = (
            hmac.compare_digest(snapshot.installation_uuid, target.expected_installation_uuid)
            and snapshot.target_reference == target.target_reference
            and snapshot.database_name == target.database_name
            and snapshot.database_name.casefold().startswith("schemapilot_phase10i")
            and _canonical_host(snapshot.endpoint_host) == _canonical_host(expected_host)
            and snapshot.endpoint_port == expected_port
            and snapshot.postgresql_version.split(".", 1)[0] == "16"
            and snapshot.schema_fingerprint == target.baseline_schema_fingerprint
            and snapshot.data_fingerprint == target.baseline_data_fingerprint
        )
    except (AttributeError, TypeError):
        matches = False
    if not matches:
        raise ControlledExecutionError("target_identity_or_baseline_mismatch")


def _validate_execution_endpoint(
    settings: Settings,
    engine: Engine,
    database_name: str,
    *,
    expected_host: str,
    expected_port: int,
) -> None:
    try:
        url = make_url(engine.url)
        if (
            url.drivername != "postgresql+psycopg"
            or url.username != "schemapilot_target_execution"
            or url.database != database_name
            or url.password is None
            or url.query
            or (url.host or "").casefold() not in {"127.0.0.1", "localhost", "::1"}
            or url.port == 5436
            or _endpoint(url)[:2]
            != _endpoint(make_url(f"postgresql://{expected_host}:{expected_port}/x"))[:2]
        ):
            raise ValueError
        endpoint = _endpoint(url)
        for name in ("app_database_url", "demo_database_url", "sandbox_database_url"):
            raw = getattr(settings, name, None)
            if raw and _endpoint(make_url(raw)) == endpoint:
                raise ValueError
    except Exception:
        raise ControlledExecutionError("target_execution_configuration_invalid") from None
    if not database_name.casefold().startswith("schemapilot_phase10i"):
        raise ControlledExecutionError("target_execution_test_binding_invalid")


def _endpoint(url: Any) -> tuple[str, int, str]:
    host = _canonical_host(url.host or "")
    return host, url.port or 5432, (url.database or "").casefold()


def _canonical_host(host: str) -> str:
    normalized = host.casefold().strip("[]").rstrip(".")
    if normalized in {"localhost", "::1", "127.0.0.1"}:
        return "loopback"
    return normalized


def _verify_backup(directory: Path, target: ValidatedBackupTarget) -> dict[str, str]:
    try:
        archive = directory / "archive.dump"
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        checksum_file = (directory / "archive.sha256").read_text(encoding="ascii").strip()
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        expected = "sha256:" + digest
        target_manifest = manifest["target"]
        baseline = manifest["baseline"]
        archive_info = manifest["archive"]
        if (
            not archive.is_file()
            or archive.stat().st_size <= 0
            or checksum_file != f"{digest}  archive.dump"
            or archive_info.get("sha256") not in {expected, digest}
            or archive_info["size_bytes"] != archive.stat().st_size
            or archive_info["format"] != "postgresql-custom"
            or manifest["completion_status"] != "verified"
            or manifest["restore_verification"] != "verified"
            or target_manifest["identity_reference"] != target.target_reference
            or target_manifest["database_name"] != target.database_name
            or baseline["schema_fingerprint"] != target.baseline_schema_fingerprint
            or baseline["data_fingerprint"] != target.baseline_data_fingerprint
        ):
            raise ValueError
        return {
            "backup_id": str(manifest["backup_id"]),
            "checksum": expected,
            "schema_fingerprint": str(baseline["schema_fingerprint"]),
            "data_fingerprint": str(baseline["data_fingerprint"]),
            "size_bytes": str(archive.stat().st_size),
        }
    except Exception:
        raise ControlledExecutionError("backup_verification_failed") from None
