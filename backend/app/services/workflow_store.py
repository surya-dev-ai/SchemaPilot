"""Persist workflow evidence in the application metadata database.

This module uses only the application engine. It does not open the source,
sandbox, or target databases, and it does not approve a target apply.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, UnsafeDatabaseConfigurationError, resolve_app_database_url
from app.db.models import (
    ApprovalRecord,
    AuditEvent,
    Base,
    MigrationWorkflow,
    WorkflowReviewDecision,
)
from app.db.session import create_app_engine
from app.schemas.planning import MigrationProposal
from app.schemas.report import SafetyReport
from app.schemas.risk import RiskAssessment
from app.schemas.rollback import RollbackReport
from app.schemas.sandbox import SandboxRun
from app.schemas.workflow import (
    ApprovalCreateRequest,
    ApprovalSummary,
    AuditEventSummary,
    ReviewDecisionSummary,
    WorkflowDetail,
    WorkflowListResponse,
    WorkflowSummary,
)
from app.services.auth import (
    AuthenticatedPrincipal,
    AuthenticationError,
    can_access_team_workspace,
    has_configured_role,
    require_authenticated_principal,
)

_RESERVED_TARGETS = frozenset(
    {
        "bookstore-demo",
        "schemapilot_bookstore",
        "schemapilot_sandbox",
        "schemapilot",
        "sandbox",
        "source",
    }
)


class WorkflowStoreError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class WorkflowStoreUnavailable(WorkflowStoreError):
    def __init__(self) -> None:
        super().__init__("app_database_unavailable", "Application database is unavailable.")


@dataclass(frozen=True)
class TargetExecutionContext:
    """Persisted application-side evidence needed for a target preflight."""

    workflow: WorkflowDetail
    review_decision: ReviewDecisionSummary | None
    evidence_error_code: str | None = None


def report_checksum(report: SafetyReport) -> str:
    payload = report.model_dump(mode="json")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def evidence_fingerprint(
    *,
    artifact_checksum: str,
    schema_fingerprint: str,
    assessment: RiskAssessment,
    sandbox: SandboxRun | None,
    rollback: RollbackReport | None,
) -> str:
    payload = {
        "artifact_checksum": artifact_checksum,
        "schema_fingerprint": schema_fingerprint,
        "risk": assessment.model_dump(mode="json"),
        "sandbox": None if sandbox is None else sandbox.model_dump(mode="json"),
        "rollback": None if rollback is None else rollback.model_dump(mode="json"),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def create_metadata_engine(settings: Settings) -> Engine:
    """Create the application metadata engine after isolation checks."""

    resolve_app_database_url(settings)
    return create_app_engine(settings)


def create_tables(engine: Engine) -> None:
    """Create metadata tables. Used by tests; production uses guarded Alembic."""

    Base.metadata.create_all(engine)


@contextmanager
def metadata_session(settings: Settings, engine: Engine | None = None) -> Iterator[Session]:
    active = engine
    owns_engine = active is None
    if active is None:
        try:
            active = create_metadata_engine(settings)
        except UnsafeDatabaseConfigurationError as exc:
            raise WorkflowStoreError("app_database_not_configured", str(exc)) from exc
        except OperationalError as exc:
            raise WorkflowStoreUnavailable from exc
    factory = sessionmaker(bind=active, autoflush=False, autocommit=False)
    session = factory()
    try:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
    finally:
        session.close()
        if owns_engine and active is not None:
            active.dispose()


def persist_workflow(
    settings: Settings,
    *,
    proposal: MigrationProposal,
    assessment: RiskAssessment,
    report: SafetyReport,
    rollback: RollbackReport | None,
    principal: AuthenticatedPrincipal | None = None,
    visibility: str = "shared",
    engine: Engine | None = None,
) -> WorkflowDetail:
    """Store one safety-report bundle, with a guarded local evidence refresh."""

    if visibility not in {"shared", "private"}:
        raise WorkflowStoreError("invalid_visibility", "Workflow visibility is invalid.")
    if settings.authentication_available and principal is None:
        raise WorkflowStoreError("authentication_required", "Sign in to save workflows.")
    if (
        settings.authentication_available
        and visibility == "shared"
        and not can_access_team_workspace(settings, principal)
    ):
        raise WorkflowStoreError(
            "team_workspace_access_denied", "Team workspace access is required."
        )
    if visibility == "private" and principal is None:
        raise WorkflowStoreError("authentication_required", "Private workflows require sign-in.")

    checksum = report_checksum(report)
    fingerprint = evidence_fingerprint(
        artifact_checksum=report.artifact_checksum,
        schema_fingerprint=report.schema_fingerprint,
        assessment=assessment,
        sandbox=report.sandbox,
        rollback=rollback,
    )
    state = "report_ready" if report.eligible_for_review else "blocked"
    workflow_id = str(uuid.uuid4())
    now = _now()
    row = MigrationWorkflow(
        id=workflow_id,
        source_id=report.source_id,
        request_text=report.request,
        intent_summary=report.interpreted_intent,
        schema_fingerprint=report.schema_fingerprint,
        migration_id=report.migration_id,
        artifact_checksum=report.artifact_checksum,
        owner_identity=principal.identity if principal else None,
        visibility=visibility,
        artifact_status=report.artifact_status,
        artifact_applied=False,
        state=state,
        plan_json=proposal.model_dump_json(),
        risk_json=assessment.model_dump_json(),
        sandbox_json=None if report.sandbox is None else report.sandbox.model_dump_json(),
        rollback_json=None if rollback is None else rollback.model_dump_json(),
        report_json=report.model_dump_json(),
        report_checksum=checksum,
        evidence_fingerprint=fingerprint,
        eligible_for_review=report.eligible_for_review,
        fully_reversible=report.fully_reversible,
        rollback_status=report.rollback_status,
        report_stale=False,
        created_at=now,
        updated_at=now,
    )
    try:
        with metadata_session(settings, engine) as session:
            existing = session.scalar(
                select(MigrationWorkflow).where(
                    MigrationWorkflow.migration_id == report.migration_id,
                    MigrationWorkflow.artifact_checksum == report.artifact_checksum,
                )
            )
            if existing is not None:
                # A first report may have been saved before a corrected safety
                # policy made the same sandbox-only artifact reviewable. Allow
                # only that one-way refresh in unauthenticated local mode; keep
                # the workflow identity and audit trail, and never revise an
                # approved or applied workflow.
                approvals = session.scalar(
                    select(ApprovalRecord.id)
                    .where(ApprovalRecord.workflow_id == existing.id)
                    .limit(1)
                )
                can_refresh = (
                    not settings.authentication_available
                    and existing.state == "blocked"
                    and not existing.eligible_for_review
                    and not existing.report_stale
                    and not existing.artifact_applied
                    and not report.applied
                    and report.eligible_for_review
                    and approvals is None
                    and existing.report_checksum != checksum
                )
                if not can_refresh:
                    raise WorkflowStoreError(
                        "duplicate_workflow_artifact",
                        "A workflow already exists for this migration id and artifact checksum.",
                    )

                previous_report_checksum = existing.report_checksum
                existing.source_id = report.source_id
                existing.request_text = report.request
                existing.intent_summary = report.interpreted_intent
                existing.schema_fingerprint = report.schema_fingerprint
                existing.artifact_status = report.artifact_status
                existing.state = state
                existing.plan_json = proposal.model_dump_json()
                existing.risk_json = assessment.model_dump_json()
                existing.sandbox_json = (
                    None if report.sandbox is None else report.sandbox.model_dump_json()
                )
                existing.rollback_json = (
                    None if rollback is None else rollback.model_dump_json()
                )
                existing.report_json = report.model_dump_json()
                existing.report_checksum = checksum
                existing.evidence_fingerprint = fingerprint
                existing.eligible_for_review = report.eligible_for_review
                existing.fully_reversible = report.fully_reversible
                existing.rollback_status = report.rollback_status
                existing.report_stale = False
                existing.updated_at = now
                session.add(
                    _audit(
                        existing.id,
                        "workflow_evidence_refreshed",
                        {
                            "migration_id": report.migration_id,
                            "artifact_checksum": report.artifact_checksum,
                            "previous_report_checksum": previous_report_checksum,
                            "report_checksum": checksum,
                            "eligible_for_review": report.eligible_for_review,
                            "state": state,
                            "interpretation_path": proposal.interpretation_path,
                            "provider_status": proposal.provider_status,
                            "schema_fingerprint": report.schema_fingerprint,
                        },
                    )
                )
                session.flush()
                return _detail(session, existing)

            session.add(row)
            session.add(
                _audit(
                    workflow_id,
                    "workflow_persisted",
                    {
                        "migration_id": report.migration_id,
                        "artifact_checksum": report.artifact_checksum,
                        "report_checksum": checksum,
                        "eligible_for_review": report.eligible_for_review,
                        "state": state,
                        "interpretation_path": proposal.interpretation_path,
                        "provider_status": proposal.provider_status,
                        "schema_fingerprint": report.schema_fingerprint,
                    },
                )
            )
            session.flush()
            return _detail(session, row)
    except IntegrityError as exc:
        raise WorkflowStoreError(
            "duplicate_workflow_artifact",
            "A workflow already exists for this migration id and artifact checksum.",
        ) from exc
    except OperationalError as exc:
        raise WorkflowStoreUnavailable from exc


def list_workflows(
    settings: Settings,
    engine: Engine | None = None,
    *,
    principal: AuthenticatedPrincipal | None = None,
) -> WorkflowListResponse:
    try:
        with metadata_session(settings, engine) as session:
            query = select(MigrationWorkflow)
            if settings.authentication_available:
                if principal is None:
                    raise WorkflowStoreError("unauthenticated", "Sign in to view workflow history.")
                owned_private = (MigrationWorkflow.owner_identity == principal.identity) & (
                    MigrationWorkflow.visibility == "private"
                )
                if can_access_team_workspace(settings, principal):
                    query = query.where(
                        or_(MigrationWorkflow.visibility == "shared", owned_private)
                    )
                else:
                    query = query.where(owned_private)
            rows = session.scalars(query.order_by(MigrationWorkflow.created_at.desc())).all()
            return WorkflowListResponse(workflows=[_summary(row) for row in rows])
    except OperationalError as exc:
        raise WorkflowStoreUnavailable from exc


def get_workflow(
    settings: Settings,
    workflow_id: str,
    *,
    current_fingerprint: str | None = None,
    principal: AuthenticatedPrincipal | None = None,
    engine: Engine | None = None,
) -> WorkflowDetail:
    try:
        with metadata_session(settings, engine) as session:
            row = session.get(MigrationWorkflow, workflow_id)
            if row is None:
                raise WorkflowStoreError("workflow_not_found", "The workflow was not found.")
            _require_workflow_access(settings, row, principal)
            if current_fingerprint is not None and current_fingerprint != row.evidence_fingerprint:
                row.report_stale = True
                row.eligible_for_review = False
                if row.state == "report_ready":
                    row.state = "blocked"
                row.updated_at = _now()
                session.add(
                    _audit(
                        row.id,
                        "report_marked_stale",
                        {
                            "stored_evidence_fingerprint": row.evidence_fingerprint,
                            "current_evidence_fingerprint": current_fingerprint,
                        },
                    )
                )
                session.flush()
            return _detail(session, row)
    except OperationalError as exc:
        raise WorkflowStoreUnavailable from exc


def get_target_execution_context(
    settings: Settings,
    workflow_id: str,
    *,
    principal: AuthenticatedPrincipal | None = None,
    engine: Engine | None = None,
) -> TargetExecutionContext:
    """Load and revalidate persisted workflow, review, and evidence records.

    This reads only the application metadata database. It never connects to the
    target and does not execute migration artifacts.
    """

    try:
        with metadata_session(settings, engine) as session:
            row = session.get(MigrationWorkflow, workflow_id)
            if row is None:
                raise WorkflowStoreError("workflow_not_found", "The workflow was not found.")
            _require_workflow_access(settings, row, principal)
            report, rollback = _current_review_package(row)
            if _stored_evidence_fingerprint(row, report, rollback) != row.evidence_fingerprint:
                raise WorkflowStoreError(
                    "stale_review_evidence",
                    "The persisted workflow evidence fingerprint is stale.",
                )
            decision = session.scalar(
                select(WorkflowReviewDecision).where(
                    WorkflowReviewDecision.workflow_id == row.id
                )
            )
            evidence_error_code = None
            if decision is not None and decision.decision == "approved":
                try:
                    _validate_review_evidence(row, report, rollback)
                except WorkflowStoreError as exc:
                    evidence_error_code = exc.code
            return TargetExecutionContext(
                workflow=_detail(session, row),
                review_decision=(
                    None
                    if decision is None
                    else _review_decision_summary(
                        decision,
                        "approved_for_target_setup"
                        if decision.decision == "approved"
                        else "rejected",
                    )
                ),
                evidence_error_code=evidence_error_code,
            )
    except OperationalError as exc:
        raise WorkflowStoreUnavailable from exc


def record_approval(
    settings: Settings,
    workflow_id: str,
    body: ApprovalCreateRequest,
    *,
    expected_artifact_checksum: str | None = None,
    expected_report_checksum: str | None = None,
    current_fingerprint: str | None = None,
    principal: AuthenticatedPrincipal | None = None,
    engine: Engine | None = None,
) -> ApprovalSummary:
    """Record an approval binding only for an authenticated principal.

    This is not target execution. Request-body usernames are ignored; the
    principal must come from server-side authentication.
    """

    if body.confirm is not True:
        raise WorkflowStoreError("approval_not_confirmed", "Approval requires confirm=true.")
    try:
        authenticated = require_authenticated_principal(settings, principal)
    except AuthenticationError as exc:
        raise WorkflowStoreError(exc.code, exc.message) from exc
    if not has_configured_role(settings, authenticated, "approver"):
        raise WorkflowStoreError("permission_denied", "The approver role is required.")
    target = body.target_identity
    if target.lower() in _RESERVED_TARGETS:
        raise WorkflowStoreError(
            "invalid_target_identity",
            "The target identity must not name the source, sandbox, or application database.",
        )
    pending_error: WorkflowStoreError | None = None
    summary: ApprovalSummary | None = None
    try:
        with metadata_session(settings, engine) as session:
            row = session.get(MigrationWorkflow, workflow_id)
            if row is None:
                pending_error = WorkflowStoreError(
                    "workflow_not_found",
                    "The workflow was not found.",
                )
            elif not _can_access_workflow(settings, row, authenticated):
                pending_error = WorkflowStoreError(
                    "workflow_not_found", "The workflow was not found."
                )
            elif (
                current_fingerprint is not None and current_fingerprint != row.evidence_fingerprint
            ):
                row.report_stale = True
                row.eligible_for_review = False
                row.state = "blocked"
                row.updated_at = _now()
                session.add(_audit(row.id, "approval_rejected_stale", {"target_identity": target}))
                pending_error = WorkflowStoreError(
                    "stale_safety_report",
                    "The safety report is stale relative to the current evidence.",
                )
            elif row.report_stale:
                session.add(_audit(row.id, "approval_rejected_stale", {"target_identity": target}))
                pending_error = WorkflowStoreError(
                    "stale_safety_report",
                    "The safety report is marked stale and cannot be approved.",
                )
            elif row.owner_identity == authenticated.identity:
                pending_error = WorkflowStoreError(
                    "self_approval_forbidden",
                    "A workflow owner cannot approve their own workflow.",
                )
            elif expected_artifact_checksum and expected_artifact_checksum != row.artifact_checksum:
                session.add(
                    _audit(
                        row.id,
                        "approval_rejected_checksum",
                        {
                            "expected_artifact_checksum": expected_artifact_checksum,
                            "stored_artifact_checksum": row.artifact_checksum,
                        },
                    )
                )
                pending_error = WorkflowStoreError(
                    "artifact_checksum_mismatch",
                    "The approval is not bound to this workflow's artifact checksum.",
                )
            elif expected_report_checksum and expected_report_checksum != row.report_checksum:
                session.add(
                    _audit(
                        row.id,
                        "approval_rejected_report_checksum",
                        {
                            "expected_report_checksum": expected_report_checksum,
                            "stored_report_checksum": row.report_checksum,
                        },
                    )
                )
                pending_error = WorkflowStoreError(
                    "report_checksum_mismatch",
                    "The approval is not bound to this workflow's report checksum.",
                )
            elif not row.eligible_for_review:
                session.add(
                    _audit(row.id, "approval_rejected_ineligible", {"target_identity": target})
                )
                pending_error = WorkflowStoreError(
                    "not_eligible_for_review",
                    "The workflow is not eligible for review.",
                )
            else:
                report = SafetyReport.model_validate_json(row.report_json)
                if report.blocking_reasons or report.missing_evidence:
                    session.add(
                        _audit(row.id, "approval_rejected_blockers", {"target_identity": target})
                    )
                    pending_error = WorkflowStoreError(
                        "evidence_incomplete",
                        "Policy blockers or missing evidence prevent approval.",
                    )
                elif report.rollback_status not in {"exact_restoration", "partial_restoration"}:
                    session.add(
                        _audit(
                            row.id,
                            "approval_rejected_rollback",
                            {"rollback_status": report.rollback_status},
                        )
                    )
                    pending_error = WorkflowStoreError(
                        "rollback_not_verified",
                        "Approval requires exact_restoration or partial_restoration.",
                    )
                elif (
                    report.snapshot_recovery is None
                    or report.snapshot_recovery.backup_status != "verified"
                    or report.snapshot_recovery.restore_status != "restore_verified"
                ):
                    session.add(
                        _audit(
                            row.id,
                            "approval_rejected_snapshot_recovery",
                            {
                                "backup_status": (
                                    report.snapshot_recovery.backup_status
                                    if report.snapshot_recovery
                                    else "missing"
                                ),
                                "restore_status": (
                                    report.snapshot_recovery.restore_status
                                    if report.snapshot_recovery
                                    else "missing"
                                ),
                            },
                        )
                    )
                    pending_error = WorkflowStoreError(
                        "snapshot_recovery_not_verified",
                        "Approval requires a verified sandbox checkpoint restoration.",
                    )
                else:
                    approval = ApprovalRecord(
                        id=str(uuid.uuid4()),
                        workflow_id=row.id,
                        migration_id=row.migration_id,
                        artifact_checksum=row.artifact_checksum,
                        report_checksum=row.report_checksum,
                        target_identity=target,
                        decision="recorded",
                        authentication_available=True,
                        approver_identity=authenticated.identity,
                        limitation=(
                            "Approval recorded for an authenticated principal. "
                            "This is not target execution."
                        ),
                        created_at=_now(),
                    )
                    try:
                        session.add(approval)
                        row.state = "approval_recorded"
                        row.updated_at = _now()
                        session.add(
                            _audit(
                                row.id,
                                "approval_recorded",
                                {
                                    "approval_id": approval.id,
                                    "target_identity": target,
                                    "artifact_checksum": row.artifact_checksum,
                                    "report_checksum": row.report_checksum,
                                    "authentication_available": True,
                                    "approver_identity": authenticated.identity,
                                },
                            )
                        )
                        session.flush()
                        summary = _approval_summary(approval)
                    except IntegrityError as exc:
                        pending_error = WorkflowStoreError(
                            "duplicate_approval",
                            "An approval already exists for this artifact, report, and target.",
                        )
                        del exc
    except OperationalError as exc:
        raise WorkflowStoreUnavailable from exc
    if pending_error is not None:
        raise pending_error
    if summary is None:
        raise WorkflowStoreError("approval_failed", "The approval could not be recorded.")
    return summary


def record_review_decision(
    settings: Settings,
    workflow_id: str,
    *,
    decision: str,
    confirm: bool,
    artifact_checksum: str,
    report_checksum: str,
    evidence_fingerprint: str,
    reason: str | None = None,
    principal: AuthenticatedPrincipal | None = None,
    engine: Engine | None = None,
) -> ReviewDecisionSummary:
    """Persist one authenticated, target-independent decision for a package.

    Evidence is reconstructed from the immutable workflow payloads and their
    stored checksums. This path uses only the application metadata database;
    it never inspects or connects to a source, sandbox, or target database.
    """

    if decision not in {"approved", "rejected"}:
        raise WorkflowStoreError("invalid_review_decision", "The review decision is invalid.")
    if confirm is not True:
        raise WorkflowStoreError(
            "review_decision_not_confirmed", "A review decision requires confirm=true."
        )
    normalized_reason = reason.strip() if reason is not None else None
    if decision == "rejected" and not normalized_reason:
        raise WorkflowStoreError("rejection_reason_required", "A rejection reason is required.")
    if decision == "approved" and normalized_reason is not None:
        raise WorkflowStoreError(
            "invalid_review_reason", "An approval must not include a rejection reason."
        )
    try:
        authenticated = require_authenticated_principal(settings, principal)
    except AuthenticationError as exc:
        raise WorkflowStoreError(exc.code, exc.message) from exc
    if not has_configured_role(settings, authenticated, "approver"):
        raise WorkflowStoreError("permission_denied", "The approver role is required.")

    decision_record: ReviewDecisionSummary | None = None
    try:
        with metadata_session(settings, engine) as session:
            row = session.get(MigrationWorkflow, workflow_id)
            if row is None or not _can_access_workflow(settings, row, authenticated):
                raise WorkflowStoreError("workflow_not_found", "The workflow was not found.")

            if row.state in {"approval_recorded", "approved_for_target_setup", "rejected"}:
                raise WorkflowStoreError(
                    "workflow_terminal", "A terminal decision already exists for this workflow."
                )
            if row.report_stale:
                raise WorkflowStoreError(
                    "stale_review_evidence", "The review evidence is stale and must be refreshed."
                )
            if artifact_checksum != row.artifact_checksum:
                raise WorkflowStoreError(
                    "artifact_checksum_mismatch",
                    "The reviewed artifact checksum does not match the workflow.",
                )
            if report_checksum != row.report_checksum:
                raise WorkflowStoreError(
                    "report_checksum_mismatch",
                    "The reviewed report checksum does not match the workflow.",
                )

            report, rollback = _current_review_package(row)
            current_fingerprint = _stored_evidence_fingerprint(row, report, rollback)
            if (
                current_fingerprint != row.evidence_fingerprint
                or evidence_fingerprint != current_fingerprint
            ):
                raise WorkflowStoreError(
                    "stale_review_evidence",
                    "The reviewed evidence fingerprint is stale or inconsistent.",
                )

            existing = session.scalar(
                select(WorkflowReviewDecision.id).where(
                    WorkflowReviewDecision.workflow_id == row.id
                )
            )
            if existing is not None:
                raise WorkflowStoreError(
                    "decision_already_recorded", "A review decision is already recorded."
                )

            if decision == "approved":
                if row.owner_identity == authenticated.identity:
                    raise WorkflowStoreError(
                        "self_approval_forbidden",
                        "A workflow owner cannot approve their own workflow.",
                    )
                _require_review_eligible_evidence(row, report, rollback)
                if row.state != "report_ready":
                    raise WorkflowStoreError(
                        "workflow_terminal",
                        "Only an eligible report-ready workflow can be approved.",
                    )

            now = _now()
            record = WorkflowReviewDecision(
                id=str(uuid.uuid4()),
                workflow_id=row.id,
                migration_id=row.migration_id,
                decision=decision,
                artifact_checksum=row.artifact_checksum,
                report_checksum=row.report_checksum,
                evidence_fingerprint=current_fingerprint,
                reviewer_identity=authenticated.identity,
                reason=normalized_reason,
                created_at=now,
            )
            row.state = (
                "approved_for_target_setup" if decision == "approved" else "rejected"
            )
            row.updated_at = now
            session.add(record)
            session.add(
                _audit(
                    row.id,
                    f"review_{decision}",
                    {
                        "review_decision_id": record.id,
                        "workflow_id": row.id,
                        "migration_id": row.migration_id,
                        "decision": decision,
                        "reviewer_identity": authenticated.identity,
                        "artifact_checksum": row.artifact_checksum,
                        "report_checksum": row.report_checksum,
                        "evidence_fingerprint": current_fingerprint,
                        **({"reason": normalized_reason} if normalized_reason else {}),
                    },
                )
            )
            session.flush()
            decision_record = _review_decision_summary(record, row.state)
    except IntegrityError as exc:
        raise WorkflowStoreError(
            "decision_already_recorded", "A review decision is already recorded."
        ) from exc
    except OperationalError as exc:
        raise WorkflowStoreUnavailable from exc

    if decision_record is None:
        raise WorkflowStoreError("review_decision_failed", "The review decision was not recorded.")
    return decision_record


def _current_review_package(
    row: MigrationWorkflow,
) -> tuple[SafetyReport, RollbackReport | None]:
    try:
        report = SafetyReport.model_validate_json(row.report_json)
        proposal = MigrationProposal.model_validate_json(row.plan_json)
        assessment = RiskAssessment.model_validate_json(row.risk_json)
        rollback = (
            RollbackReport.model_validate_json(row.rollback_json)
            if row.rollback_json is not None
            else None
        )
    except (ValueError, TypeError) as exc:
        raise WorkflowStoreError(
            "evidence_incomplete", "The stored review package evidence is invalid."
        ) from exc

    if (
        report_checksum(report) != row.report_checksum
        or report.request != row.request_text
        or report.migration_id != row.migration_id
        or report.artifact_checksum != row.artifact_checksum
        or report.schema_fingerprint != row.schema_fingerprint
        or proposal.request != row.request_text
        or proposal.source_id != row.source_id
        or proposal.schema_fingerprint != row.schema_fingerprint
    ):
        raise WorkflowStoreError(
            "stale_review_evidence", "The persisted package no longer matches its workflow."
        )
    del assessment  # Parsed here to reject malformed risk evidence before approval.
    return report, rollback


def _stored_evidence_fingerprint(
    row: MigrationWorkflow,
    report: SafetyReport,
    rollback: RollbackReport | None,
) -> str:
    try:
        assessment = RiskAssessment.model_validate_json(row.risk_json)
        return evidence_fingerprint(
            artifact_checksum=row.artifact_checksum,
            schema_fingerprint=row.schema_fingerprint,
            assessment=assessment,
            sandbox=report.sandbox,
            rollback=rollback,
        )
    except (ValueError, TypeError) as exc:
        raise WorkflowStoreError(
            "evidence_incomplete", "The stored review evidence is incomplete."
        ) from exc


def _require_review_eligible_evidence(
    row: MigrationWorkflow,
    report: SafetyReport,
    rollback: RollbackReport | None,
) -> None:
    _validate_review_evidence(row, report, rollback)
    if not row.eligible_for_review or row.state != "report_ready":
        raise WorkflowStoreError(
            "not_eligible_for_review", "The workflow is not eligible for review."
        )


def _validate_review_evidence(
    row: MigrationWorkflow,
    report: SafetyReport,
    rollback: RollbackReport | None,
) -> None:
    """Revalidate persisted sandbox, downgrade and checkpoint evidence."""

    if report.sandbox is None or (
        report.sandbox.result != "passed"
        or report.sandbox.upgrade_applied is not True
        or report.sandbox.migration_id != row.migration_id
        or report.sandbox.artifact_checksum != row.artifact_checksum
    ):
        raise WorkflowStoreError(
            "sandbox_validation_not_verified",
            "Approval requires successful sandbox validation for this artifact.",
        )
    if report.snapshot_session_id is not None and (
        report.sandbox.snapshot_session_id != report.snapshot_session_id
    ):
        raise WorkflowStoreError(
            "sandbox_validation_not_verified",
            "Sandbox validation does not match the reviewed checkpoint session.",
        )
    if (
        rollback is None
        or not report.downgrade_executed
        or not rollback.downgrade_executed
        or rollback.migration_id != row.migration_id
        or rollback.artifact_checksum != row.artifact_checksum
        or report.rollback_status not in {"exact_restoration", "partial_restoration"}
        or rollback.status != report.rollback_status
        or rollback.upgrade is None
        or rollback.upgrade.result != "passed"
        or rollback.upgrade.migration_id != row.migration_id
        or rollback.upgrade.artifact_checksum != row.artifact_checksum
        or rollback.upgrade.model_dump(mode="json")
        != report.sandbox.model_dump(mode="json")
    ):
        raise WorkflowStoreError(
            "downgrade_not_verified",
            "Approval requires verified migration downgrade evidence.",
        )
    if report.fully_reversible is not (rollback.status == "exact_restoration"):
        raise WorkflowStoreError(
            "downgrade_not_verified",
            "Rollback reversibility does not match its recorded restoration status.",
        )
    if report.baseline_evidence is None or rollback.baseline is None:
        raise WorkflowStoreError(
            "evidence_incomplete", "Approval requires captured sandbox baseline evidence."
        )
    if (
        report.baseline_evidence.schema_fingerprint != row.schema_fingerprint
        or rollback.baseline.schema_fingerprint != row.schema_fingerprint
        or report.baseline_evidence.tables != rollback.baseline.tables
        or report.baseline_evidence.row_counts != rollback.baseline.row_counts
    ):
        raise WorkflowStoreError(
            "evidence_incomplete", "The sandbox baseline does not match the artifact schema."
        )

    snapshot = report.snapshot_recovery
    if (
        snapshot is None
        or rollback.snapshot_recovery is None
        or snapshot.model_dump(mode="json")
        != rollback.snapshot_recovery.model_dump(mode="json")
        or report.snapshot_session_id != rollback.snapshot_session_id
        or snapshot.backup_status != "verified"
        or snapshot.restore_status != "restore_verified"
        or snapshot.schema_match is not True
        or snapshot.data_match is not True
        or not snapshot.baseline_schema_fingerprint
        or snapshot.baseline_schema_fingerprint != snapshot.restored_schema_fingerprint
        or snapshot.baseline_schema_fingerprint != row.schema_fingerprint
        or not snapshot.baseline_data_fingerprint
        or snapshot.baseline_data_fingerprint != snapshot.restored_data_fingerprint
        or not snapshot.checkpoint_id
    ):
        raise WorkflowStoreError(
            "snapshot_recovery_not_verified",
            "Approval requires matching schema and data verification from sandbox "
            "snapshot recovery.",
        )
    if report.blocking_reasons or report.missing_evidence or not report.eligible_for_review:
        raise WorkflowStoreError(
            "evidence_incomplete", "Policy blockers or missing evidence prevent approval."
        )


def _detail(session: Session, row: MigrationWorkflow) -> WorkflowDetail:
    approvals = session.scalars(
        select(ApprovalRecord)
        .where(ApprovalRecord.workflow_id == row.id)
        .order_by(ApprovalRecord.created_at.asc())
    ).all()
    events = session.scalars(
        select(AuditEvent)
        .where(AuditEvent.workflow_id == row.id)
        .order_by(AuditEvent.created_at.asc())
    ).all()
    report = SafetyReport.model_validate_json(row.report_json)
    return WorkflowDetail(
        id=row.id,
        source_id=row.source_id,
        migration_id=row.migration_id,
        artifact_checksum=row.artifact_checksum,
        artifact_status=row.artifact_status,
        artifact_applied=False,
        schema_fingerprint=row.schema_fingerprint,
        visibility=row.visibility,  # type: ignore[arg-type]
        state=row.state,  # type: ignore[arg-type]
        report_checksum=row.report_checksum,
        evidence_fingerprint=row.evidence_fingerprint,
        report_stale=row.report_stale,
        eligible_for_review=row.eligible_for_review and not row.report_stale,
        fully_reversible=row.fully_reversible,
        rollback_status=row.rollback_status,  # type: ignore[arg-type]
        report=report,
        approvals=[_approval_summary(item) for item in approvals],
        audit_events=[_audit_summary(item) for item in events],
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
    )


def _summary(row: MigrationWorkflow) -> WorkflowSummary:
    return WorkflowSummary(
        id=row.id,
        source_id=row.source_id,
        migration_id=row.migration_id,
        artifact_checksum=row.artifact_checksum,
        schema_fingerprint=row.schema_fingerprint,
        visibility=row.visibility,  # type: ignore[arg-type]
        state=row.state,  # type: ignore[arg-type]
        eligible_for_review=row.eligible_for_review and not row.report_stale,
        report_stale=row.report_stale,
        rollback_status=row.rollback_status,  # type: ignore[arg-type]
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
    )


def _approval_summary(row: ApprovalRecord) -> ApprovalSummary:
    return ApprovalSummary(
        id=row.id,
        migration_id=row.migration_id,
        artifact_checksum=row.artifact_checksum,
        report_checksum=row.report_checksum,
        target_identity=row.target_identity,
        decision=row.decision,  # type: ignore[arg-type]
        authentication_available=row.authentication_available,
        approver_identity=row.approver_identity,
        limitation=row.limitation,
        created_at=_iso(row.created_at),
    )


def _review_decision_summary(
    row: WorkflowReviewDecision,
    workflow_state: str,
) -> ReviewDecisionSummary:
    return ReviewDecisionSummary(
        id=row.id,
        workflow_id=row.workflow_id,
        migration_id=row.migration_id,
        decision=row.decision,  # type: ignore[arg-type]
        artifact_checksum=row.artifact_checksum,
        report_checksum=row.report_checksum,
        evidence_fingerprint=row.evidence_fingerprint,
        reviewer_identity=row.reviewer_identity,
        reason=row.reason,
        workflow_state=workflow_state,  # type: ignore[arg-type]
        created_at=_iso(row.created_at),
    )


def _require_workflow_access(
    settings: Settings,
    row: MigrationWorkflow,
    principal: AuthenticatedPrincipal | None,
) -> None:
    if not _can_access_workflow(settings, row, principal):
        raise WorkflowStoreError("workflow_not_found", "The workflow was not found.")


def _can_access_workflow(
    settings: Settings,
    row: MigrationWorkflow,
    principal: AuthenticatedPrincipal | None,
) -> bool:
    if not settings.authentication_available:
        return True
    if principal is None:
        return False
    return (row.visibility == "shared" and can_access_team_workspace(settings, principal)) or (
        row.visibility == "private" and row.owner_identity == principal.identity
    )


def _audit_summary(row: AuditEvent) -> AuditEventSummary:
    return AuditEventSummary(
        id=row.id,
        event_type=row.event_type,
        detail=json.loads(row.detail_json),
        created_at=_iso(row.created_at),
    )


def _audit(workflow_id: str | None, event_type: str, detail: dict[str, object]) -> AuditEvent:
    return AuditEvent(
        id=str(uuid.uuid4()),
        workflow_id=workflow_id,
        event_type=event_type,
        detail_json=json.dumps(detail, sort_keys=True, separators=(",", ":"), ensure_ascii=True),
        created_at=_now(),
    )


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC).isoformat()
    return value.isoformat()
