"""Persisted workflow history and approval foundation routes."""

import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.config import Settings, UnsafeDatabaseConfigurationError
from app.schemas.workflow import (
    ApprovalCreateRequest,
    ApprovalSummary,
    ReviewDecisionRequest,
    ReviewDecisionSummary,
    TargetExecutionPreflightResponse,
    TargetExecutionResponse,
    WorkflowDetail,
    WorkflowListResponse,
    WorkflowPackageResponse,
    WorkflowPersistRequest,
)
from app.services.auth import (
    principal_from_request,
    require_approver,
    require_engineer,
)
from app.services.llm.assisted_planner import create_proposal
from app.services.migration_generator import ARTIFACTS_DIR, generate_migration
from app.services.report_service import artifact_matches_plan, build_safety_report
from app.services.risk_engine import assess_risk
from app.services.rollback_evidence_store import RollbackEvidenceError, load_rollback_evidence
from app.services.sandbox_checkpoint_store import (
    SandboxCheckpointSessionError,
    load_checkpoint_session,
)
from app.services.sandbox_manager import SandboxRejected, load_verified_artifact
from app.services.schema_inspector import inspect_sandbox, inspect_source
from app.services.source_manager import (
    BOOKSTORE_SOURCE_ID,
    SANDBOX_SOURCE_ID,
    SourceNotConfiguredError,
    SourceNotFoundError,
    SourceNotReadOnlyError,
    SourceUnavailableError,
    UnexpectedSourceDatabaseError,
)
from app.services.target_execution import (
    TargetExecutionPreflight,
    TargetExecutionRejected,
    assert_target_execution_preconditions,
)
from app.services.target_execution_service import (
    ControlledExecutionError,
    execute_approved_workflow,
)
from app.services.target_inspector import TargetInspectionError, validate_target_configuration
from app.services.workflow_store import (
    WorkflowStoreError,
    WorkflowStoreUnavailable,
    get_target_execution_context,
    get_workflow,
    list_workflows,
    persist_workflow,
    record_approval,
    record_review_decision,
    report_checksum,
)

router = APIRouter(tags=["workflows"])


@router.post(
    "/workflows/{workflow_id}/target-execution",
    response_model=TargetExecutionResponse,
    dependencies=[Depends(require_approver)],
)
def execute_target_workflow(workflow_id: str, request: Request) -> TargetExecutionResponse:
    """Execute persisted, approved typed operations through the protected target function."""

    settings: Settings = request.app.state.settings
    if not settings.authentication_available:
        raise HTTPException(status_code=503, detail={"error": "authentication_unavailable"})
    principal = principal_from_request(request)
    if principal is None:
        raise HTTPException(status_code=401, detail={"error": "authentication_required"})
    # This precedes runtime lookup, workflow storage, backup work, and all target
    # connection creation. Normal configuration leaves this false.
    if not settings.target_execution_enabled:
        raise HTTPException(status_code=409, detail={"error": "target_execution_disabled"})
    runtime = getattr(request.app.state, "target_execution_runtime", None)
    try:
        result = execute_approved_workflow(settings, workflow_id, principal, runtime)
    except ControlledExecutionError as exc:
        status = (
            503
            if exc.code
            in {
                "authentication_unavailable",
                "app_database_unavailable",
                "target_execution_unconfigured",
                "execution_failed_or_uncertain",
            }
            else 409
        )
        raise HTTPException(status_code=status, detail={"error": exc.code}) from None
    except Exception:
        # Database driver and provider diagnostics can contain endpoints or
        # parameters. Keep them out of API responses.
        raise HTTPException(
            status_code=503,
            detail={"error": "execution_unavailable"},
        ) from None
    return TargetExecutionResponse(**result.__dict__)


@router.get(
    "/workflows/{workflow_id}/target-execution-preflight",
    response_model=TargetExecutionPreflightResponse,
)
def read_target_execution_preflight(
    workflow_id: str,
    request: Request,
) -> TargetExecutionPreflightResponse:
    """Evaluate persisted workflow evidence without touching the target database."""

    settings: Settings = request.app.state.settings
    principal = require_approver(request)
    if not settings.authentication_available:
        raise HTTPException(
            status_code=503,
            detail={"error": "authentication_unavailable"},
        ) from None
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail={"error": "authentication_required"},
        ) from None

    try:
        context = get_target_execution_context(
            settings,
            workflow_id,
            principal=principal,
        )
    except WorkflowStoreUnavailable:
        raise HTTPException(
            status_code=503,
            detail={"error": "app_database_unavailable"},
        ) from None
    except WorkflowStoreError as exc:
        if exc.code == "workflow_not_found":
            raise HTTPException(
                status_code=404,
                detail={"error": "workflow_not_found"},
            ) from None
        return _target_preflight_blocked(settings, workflow_id, "workflow_evidence_invalid")

    evidence_error_code = getattr(context, "evidence_error_code", None)
    if evidence_error_code:
        return _target_preflight_blocked(settings, workflow_id, evidence_error_code)

    workflow = context.workflow
    try:
        target = validate_target_configuration(settings)
    except TargetInspectionError as exc:
        code = (
            "target_not_configured"
            if exc.code == "target_not_configured"
            else "target_identity_rejected"
        )
        return _target_preflight_blocked(settings, workflow_id, code)

    try:
        artifact = load_verified_artifact(ARTIFACTS_DIR, workflow.migration_id)
    except (SandboxRejected, OSError):
        return _target_preflight_blocked(settings, workflow_id, "artifact_integrity_failed")

    if (
        artifact.migration_id != workflow.migration_id
        or artifact.source_id != workflow.source_id
        or artifact.checksum != workflow.artifact_checksum
        or workflow.report.migration_id != workflow.migration_id
        or workflow.report.source_id != workflow.source_id
        or workflow.report.artifact_checksum != workflow.artifact_checksum
        or report_checksum(workflow.report) != workflow.report_checksum
    ):
        code = (
            "artifact_checksum_mismatch"
            if artifact.checksum != workflow.artifact_checksum
            or workflow.report.artifact_checksum != workflow.artifact_checksum
            else "report_checksum_mismatch"
        )
        return _target_preflight_blocked(settings, workflow_id, code)

    review = context.review_decision
    if review is not None:
        if review.decision == "rejected":
            return _target_preflight_blocked(settings, workflow_id, "approval_rejected")
        if (
            review.workflow_id != workflow.id
            or review.migration_id != workflow.migration_id
            or review.workflow_state != "approved_for_target_setup"
            or workflow.state not in {"approved_for_target_setup", "approval_recorded"}
        ):
            return _target_preflight_blocked(settings, workflow_id, "approval_binding_mismatch")
        if review.artifact_checksum != workflow.artifact_checksum:
            return _target_preflight_blocked(
                settings, workflow_id, "artifact_checksum_mismatch"
            )
        if review.report_checksum != workflow.report_checksum:
            return _target_preflight_blocked(settings, workflow_id, "report_checksum_mismatch")
        if review.evidence_fingerprint != workflow.evidence_fingerprint:
            return _target_preflight_blocked(
                settings, workflow_id, "evidence_fingerprint_mismatch"
            )

    approvals = workflow.approvals
    approval = next(
        (item for item in approvals if item.target_identity == target.expected_identity),
        None,
    )
    if approval is None and len(approvals) == 1:
        # Preserve the actual persisted identity so the preflight reports a
        # target-identity mismatch instead of treating a wrong-target approval
        # as if no approval existed.
        approval = approvals[0]
    if approval is not None and approval.migration_id != workflow.migration_id:
        return _target_preflight_blocked(settings, workflow_id, "approval_binding_mismatch")
    review_approved = review is not None and review.decision == "approved"
    approval_present = bool(
        review_approved and approval is not None and approval.decision == "recorded"
    )
    report = workflow.report
    sandbox = report.sandbox
    rollback_verified = bool(
        report.downgrade_executed is True
        and report.rollback_status == workflow.rollback_status
        and workflow.rollback_status in {"exact_restoration", "partial_restoration"}
    )
    snapshot = report.snapshot_recovery
    checkpoint_recovery_verified = bool(
        snapshot is not None
        and snapshot.checkpoint_id
        and snapshot.backup_status == "verified"
        and snapshot.restore_status == "restore_verified"
        and snapshot.schema_match is True
        and snapshot.data_match is True
        and snapshot.baseline_schema_fingerprint == workflow.schema_fingerprint
        and snapshot.baseline_schema_fingerprint == snapshot.restored_schema_fingerprint
        and snapshot.baseline_data_fingerprint
        and snapshot.baseline_data_fingerprint == snapshot.restored_data_fingerprint
    )
    sandbox_upgrade_passed = bool(
        sandbox is not None
        and sandbox.result == "passed"
        and sandbox.upgrade_applied is True
        and sandbox.migration_id == workflow.migration_id
        and sandbox.artifact_checksum == workflow.artifact_checksum
    )
    not_run_checks = tuple(
        check.name
        for check in (sandbox.checks if sandbox is not None else [])
        if check.status == "not_run"
    )
    preflight = TargetExecutionPreflight(
        migration_id=workflow.migration_id,
        artifact_checksum=workflow.artifact_checksum,
        report_checksum=workflow.report_checksum,
        target_identity=target.expected_identity,
        schema_fingerprint=workflow.schema_fingerprint,
        rollback_status=report.rollback_status,
        eligible_for_review=workflow.eligible_for_review and report.eligible_for_review,
        report_stale=workflow.report_stale,
        policy_blocked=bool(report.blocking_reasons),
        missing_evidence=tuple(report.missing_evidence),
        not_run_checks=not_run_checks,
        sandbox_upgrade_passed=sandbox_upgrade_passed,
        downgrade_verified=rollback_verified,
        checkpoint_recovery_verified=checkpoint_recovery_verified,
        approval_present=approval_present,
        approval_target_identity=(approval.target_identity if approval else None),
        approval_artifact_checksum=(approval.artifact_checksum if approval else None),
        approval_report_checksum=(approval.report_checksum if approval else None),
        authentication_available=settings.authentication_available,
        principal=principal,
    )
    try:
        assert_target_execution_preconditions(settings, preflight)
    except TargetExecutionRejected as exc:
        return _target_preflight_blocked(settings, workflow_id, exc.code)
    return TargetExecutionPreflightResponse(
        workflow_id=workflow_id,
        preflight_status="satisfied",
        rejection_code=None,
        blocked_categories=[],
        target_execution_enabled=settings.target_execution_enabled,
    )


def _target_preflight_blocked(
    settings: Settings,
    workflow_id: str,
    code: str,
) -> TargetExecutionPreflightResponse:
    categories = {
        "approval_required": "approval",
        "approval_rejected": "approval",
        "approval_binding_mismatch": "approval",
        "target_identity_mismatch": "target_identity",
        "target_identity_rejected": "target_identity",
        "target_not_configured": "target_configuration",
        "target_execution_disabled": "execution_configuration",
        "artifact_checksum_mismatch": "artifact_integrity",
        "artifact_integrity_failed": "artifact_integrity",
        "report_checksum_mismatch": "report_integrity",
        "evidence_fingerprint_mismatch": "evidence_integrity",
        "workflow_evidence_invalid": "evidence_integrity",
        "stale_or_ineligible": "report_freshness",
        "policy_or_evidence_blocked": "policy_or_evidence",
        "rollback_not_verified": "rollback",
        "sandbox_evidence_missing": "sandbox_upgrade",
    }
    return TargetExecutionPreflightResponse(
        workflow_id=workflow_id,
        preflight_status="blocked",
        rejection_code=code,
        blocked_categories=[categories.get(code, "preflight")],
        target_execution_enabled=settings.target_execution_enabled,
    )


@router.post(
    "/sources/{source_id}/artifacts/{migration_id}/workflows",
    response_model=WorkflowDetail,
)
def persist_artifact_workflow(
    source_id: str,
    migration_id: str,
    body: WorkflowPersistRequest,
    request: Request,
) -> WorkflowDetail:
    require_engineer(request)
    _require_source(source_id)
    if body.confirm is not True:
        raise HTTPException(status_code=409, detail={"error": "workflow_not_confirmed"}) from None
    settings: Settings = request.app.state.settings
    provider = getattr(request.app.state, "llm_provider", None)
    proposal, assessment, report, rollback = _build_report(
        settings,
        source_id,
        migration_id,
        body.request,
        use_llm=body.use_llm,
        snapshot_session_id=body.snapshot_session_id,
        provider=provider,
    )
    try:
        return persist_workflow(
            settings,
            proposal=proposal,
            assessment=assessment,
            report=report,
            rollback=rollback,
            principal=principal_from_request(request),
            visibility=body.visibility,
        )
    except WorkflowStoreUnavailable:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    except WorkflowStoreError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": exc.code, "message": exc.message},
        ) from None
    except UnsafeDatabaseConfigurationError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "app_database_not_configured", "message": str(exc)},
        ) from None
    except RollbackEvidenceError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "rollback_evidence_invalid", "message": str(exc)},
        ) from None


@router.get("/workflows", response_model=WorkflowListResponse)
def read_workflows(request: Request) -> WorkflowListResponse:
    settings: Settings = request.app.state.settings
    try:
        return list_workflows(settings, principal=principal_from_request(request))
    except WorkflowStoreUnavailable:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    except WorkflowStoreError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": exc.code, "message": exc.message},
        ) from None
    except UnsafeDatabaseConfigurationError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "app_database_not_configured", "message": str(exc)},
        ) from None


@router.get("/workflows/{workflow_id}", response_model=WorkflowDetail)
def read_workflow(workflow_id: str, request: Request) -> WorkflowDetail:
    settings: Settings = request.app.state.settings
    try:
        return get_workflow(settings, workflow_id, principal=principal_from_request(request))
    except WorkflowStoreUnavailable:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    except WorkflowStoreError as exc:
        status = 404 if exc.code == "workflow_not_found" else 409
        raise HTTPException(
            status_code=status,
            detail={"error": exc.code, "message": exc.message},
        ) from None
    except UnsafeDatabaseConfigurationError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "app_database_not_configured", "message": str(exc)},
        ) from None


@router.get("/workflows/{workflow_id}/package", response_model=WorkflowPackageResponse)
def read_workflow_package(workflow_id: str, request: Request) -> WorkflowPackageResponse:
    """Return only the original checksum-verified artifact bound to this workflow."""
    settings: Settings = request.app.state.settings
    try:
        detail = get_workflow(settings, workflow_id, principal=principal_from_request(request))
    except WorkflowStoreUnavailable:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    except WorkflowStoreError as exc:
        status = 404 if exc.code == "workflow_not_found" else 409
        raise HTTPException(
            status_code=status,
            detail={"error": exc.code, "message": exc.message},
        ) from None
    except UnsafeDatabaseConfigurationError:
        raise HTTPException(
            status_code=409,
            detail={"error": "app_database_not_configured"},
        ) from None

    try:
        # The identifier comes only from the authorized persisted workflow. The
        # loader validates canonical JSON checksum, SQL and sibling Alembic file.
        artifact = load_verified_artifact(ARTIFACTS_DIR, detail.migration_id)
    except SandboxRejected as exc:
        if exc.code == "artifact_not_found":
            raise HTTPException(
                status_code=404,
                detail={"error": "migration_artifact_not_found"},
            ) from None
        raise HTTPException(
            status_code=409,
            detail={"error": "artifact_integrity_failed"},
        ) from None
    except OSError:
        raise HTTPException(
            status_code=409,
            detail={"error": "artifact_integrity_failed"},
        ) from None

    if (
        artifact.migration_id != detail.migration_id
        or artifact.checksum != detail.artifact_checksum
        or artifact.source_id != detail.source_id
        or detail.report.migration_id != detail.migration_id
        or detail.report.source_id != detail.source_id
        or detail.report.artifact_checksum != artifact.checksum
        or report_checksum(detail.report) != detail.report_checksum
    ):
        raise HTTPException(
            status_code=409,
            detail={"error": "package_artifact_mismatch"},
        ) from None

    return WorkflowPackageResponse(
        workflow_id=detail.id,
        migration_id=detail.migration_id,
        artifact_id=artifact.migration_id,
        artifact_checksum=artifact.checksum,
        report_checksum=detail.report_checksum,
        artifact_verified=True,
        summary=artifact.summary,
        upgrade_sql=artifact.sql_preview,
        downgrade_sql=artifact.downgrade_sql,
        alembic_source=artifact.alembic_source,
        reversibility=artifact.reversibility,
        operation_reversibility=[
            item.model_dump(mode="json") for item in artifact.operation_reversibility
        ],
    )


@router.post(
    "/workflows/{workflow_id}/review-decision",
    response_model=ReviewDecisionSummary,
    dependencies=[Depends(require_approver)],
)
def create_review_decision(
    workflow_id: str,
    body: ReviewDecisionRequest,
    request: Request,
) -> ReviewDecisionSummary:
    settings: Settings = request.app.state.settings
    try:
        return record_review_decision(
            settings,
            workflow_id,
            decision=body.decision,
            confirm=body.confirm,
            artifact_checksum=body.artifact_checksum,
            report_checksum=body.report_checksum,
            evidence_fingerprint=body.evidence_fingerprint,
            reason=body.reason,
            principal=principal_from_request(request),
        )
    except WorkflowStoreUnavailable:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    except WorkflowStoreError as exc:
        if exc.code == "workflow_not_found":
            raise HTTPException(
                status_code=404,
                detail={"error": "workflow_not_found"},
            ) from None
        if exc.code in {"unauthenticated", "authentication_unavailable"}:
            status = 401
        elif exc.code in {"permission_denied", "self_approval_forbidden"}:
            status = 403
        else:
            status = 409
        raise HTTPException(
            status_code=status,
            detail={"error": exc.code, "message": exc.message},
        ) from None
    except UnsafeDatabaseConfigurationError:
        raise HTTPException(
            status_code=409,
            detail={"error": "app_database_not_configured"},
        ) from None


@router.post(
    "/workflows/{workflow_id}/approvals",
    response_model=ApprovalSummary,
    dependencies=[Depends(require_approver)],
)
def create_approval(
    workflow_id: str,
    body: ApprovalCreateRequest,
    request: Request,
) -> ApprovalSummary:
    settings: Settings = request.app.state.settings
    try:
        return record_approval(
            settings,
            workflow_id,
            body,
            principal=principal_from_request(request),
        )
    except WorkflowStoreUnavailable:
        raise HTTPException(status_code=503, detail={"error": "app_database_unavailable"}) from None
    except WorkflowStoreError as exc:
        status = 404 if exc.code == "workflow_not_found" else 409
        raise HTTPException(
            status_code=status,
            detail={"error": exc.code, "message": exc.message},
        ) from None
    except UnsafeDatabaseConfigurationError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "app_database_not_configured", "message": str(exc)},
        ) from None


@router.get("/workflows/{workflow_id}/audit")
def read_audit(workflow_id: str, request: Request) -> dict[str, object]:
    detail = read_workflow(workflow_id, request)
    return {
        "workflow_id": detail.id,
        "events": [event.model_dump() for event in detail.audit_events],
    }


def _build_report(
    settings: Settings,
    source_id: str,
    migration_id: str,
    request_text: str,
    *,
    use_llm: bool = False,
    snapshot_session_id: str | None = None,
    provider=None,
):
    try:
        snapshot = (
            inspect_sandbox(settings)
            if source_id == SANDBOX_SOURCE_ID
            else inspect_source(settings, source_id)
        )
    except SourceNotFoundError:
        raise HTTPException(status_code=404, detail={"error": "unknown_source"}) from None
    except SourceNotConfiguredError:
        raise HTTPException(status_code=409, detail={"error": "source_not_configured"}) from None
    except SourceNotReadOnlyError:
        raise HTTPException(status_code=409, detail={"error": "source_not_read_only"}) from None
    except UnexpectedSourceDatabaseError:
        raise HTTPException(status_code=409, detail={"error": "unexpected_database"}) from None
    except SourceUnavailableError:
        raise HTTPException(status_code=503, detail={"error": "source_unavailable"}) from None
    proposal = create_proposal(
        settings,
        snapshot,
        request_text,
        use_llm=use_llm,
        provider=provider,
    )
    assessment = assess_risk(snapshot, proposal)
    try:
        saved = load_verified_artifact(ARTIFACTS_DIR, migration_id)
    except SandboxRejected as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": exc.code, "message": exc.message},
        ) from None
    if saved.source_id != source_id:
        raise HTTPException(
            status_code=409,
            detail={"error": "artifact_source_mismatch"},
        ) from None
    with tempfile.TemporaryDirectory() as temporary:
        fresh = generate_migration(snapshot, proposal, assessment, Path(temporary))
    matches = artifact_matches_plan(saved, fresh)
    rollback = None
    sandbox_run = None
    baseline_evidence = None
    snapshot_recovery = None
    if matches and snapshot_session_id is not None:
        try:
            session = load_checkpoint_session(snapshot_session_id, migration_id, saved.checksum)
            sandbox_run = session.validation_run
            baseline_evidence = session.baseline_evidence
            snapshot_recovery = (
                session.checkpoint
                if session.checkpoint.restore_status == "restore_verified"
                else None
            )
            rollback = load_rollback_evidence(
                migration_id,
                saved.checksum,
                session_id=snapshot_session_id,
            )
            if session.downgrade_report is not None:
                rollback = session.downgrade_report.model_copy(
                    update={"snapshot_recovery": snapshot_recovery}
                )
        except UnsafeDatabaseConfigurationError:
            rollback = None
        except SandboxCheckpointSessionError as exc:
            raise HTTPException(
                status_code=409,
                detail={"error": "sandbox_checkpoint_evidence_invalid", "message": str(exc)},
            ) from None
        except RollbackEvidenceError as exc:
            raise HTTPException(
                status_code=409,
                detail={"error": "rollback_evidence_invalid", "message": str(exc)},
            ) from None
    report = build_safety_report(
        proposal,
        assessment,
        saved,
        rollback,
        artifact_matches=matches,
        sandbox_run=sandbox_run,
        baseline_evidence=baseline_evidence,
        snapshot_recovery=snapshot_recovery,
        snapshot_session_id=snapshot_session_id,
    )
    return proposal, assessment, report, rollback


def _require_source(source_id: str) -> None:
    if source_id not in {BOOKSTORE_SOURCE_ID, SANDBOX_SOURCE_ID}:
        raise HTTPException(status_code=404, detail={"error": "unknown_source"}) from None
