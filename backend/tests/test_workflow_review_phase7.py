"""Phase 7B RED contracts for target-independent human review decisions.

The service contract proposed here is:

    record_review_decision(settings, workflow_id, *, decision, confirm,
        artifact_checksum, report_checksum, evidence_fingerprint,
        reason=None, principal, engine)

It must persist one immutable decision and audit event. It must not require a
target identity or execute SQL. These tests intentionally use SQLite only.
Concurrent decision serialization still requires the PostgreSQL integration
test documented for Phase 7F; SQLite is not evidence of PostgreSQL locking.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from app.core.config import Settings
from app.db import models as db_models
from app.db.models import Base
from app.main import create_app
from app.schemas import workflow as workflow_schema
from app.services import workflow_store
from app.services.workflow_store import (
    WorkflowStoreError,
    get_workflow,
    persist_workflow,
)
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from test_workflow_store import _eligible_bundle, _principal, _settings


@dataclass
class StoredWorkflow:
    settings: Any
    engine: Engine
    detail: Any
    owner: Any


_DEFAULT_PRINCIPAL = object()


def _store_case(
    tmp_path: Path,
    *,
    report_overrides: dict[str, Any] | None = None,
    owner: Any | None = None,
    stale: bool = False,
) -> StoredWorkflow:
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'review.db'}")
    Base.metadata.create_all(engine)
    settings = _settings(authentication_available=True)
    proposal, assessment, report, rollback = _eligible_bundle()
    if report_overrides:
        report = report.model_copy(update=report_overrides)
    owner = owner or _principal("engineer-owner", ("engineer",))
    detail = persist_workflow(
        settings,
        proposal=proposal,
        assessment=assessment,
        report=report,
        rollback=rollback,
        principal=owner,
        visibility="shared",
        engine=engine,
    )
    if stale:
        detail = get_workflow(
            settings,
            detail.id,
            current_fingerprint="sha256:different-evidence",
            engine=engine,
            principal=owner,
        )
    return StoredWorkflow(settings, engine, detail, owner)


def _decision(
    case: StoredWorkflow,
    decision: str = "approved",
    *,
    principal: Any = _DEFAULT_PRINCIPAL,
    confirm: bool = True,
    reason: str | None = None,
    artifact_checksum: str | None = None,
    report_checksum: str | None = None,
    evidence_fingerprint: str | None = None,
    **extra: Any,
) -> Any:
    """Call the Phase 7 service without allowing test input to supply identity."""
    service = getattr(workflow_store, "record_review_decision", None)
    assert callable(service), (
        "Phase 7 review-decision service is missing; current approval remains "
        "target-bound and has no approve/reject decision contract."
    )
    return service(
        case.settings,
        case.detail.id,
        decision=decision,
        confirm=confirm,
        reason=reason,
        artifact_checksum=artifact_checksum or case.detail.artifact_checksum,
        report_checksum=report_checksum or case.detail.report_checksum,
        evidence_fingerprint=evidence_fingerprint or case.detail.evidence_fingerprint,
        principal=_principal() if principal is _DEFAULT_PRINCIPAL else principal,
        engine=case.engine,
        **extra,
    )


def test_approved_complete_package_is_recorded_for_target_setup(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    result = _decision(case)
    assert result.decision == "approved"
    assert result.workflow_state == "approved_for_target_setup"
    assert result.reviewer_identity == "reviewer@example.test"
    assert result.artifact_checksum == case.detail.artifact_checksum
    assert result.report_checksum == case.detail.report_checksum
    assert result.evidence_fingerprint == case.detail.evidence_fingerprint
    assert result.created_at


def test_approval_requires_an_authenticated_principal(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    with pytest.raises(WorkflowStoreError, match="authenticated"):
        _decision(case, principal=None)


def test_approval_requires_approver_role(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    engineer = _principal("engineer-reviewer", ("engineer",))
    with pytest.raises(WorkflowStoreError, match="approver"):
        _decision(case, principal=engineer)


def test_reviewer_identity_comes_from_principal_not_request_body(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    result = _decision(case)
    assert result.reviewer_identity == "reviewer@example.test"
    assert result.reviewer_identity != "spoofed-reviewer"


def test_workflow_owner_cannot_approve_their_own_package(tmp_path: Path) -> None:
    owner = _principal("engineer-owner", ("engineer", "approver"))
    case = _store_case(tmp_path, owner=owner)
    with pytest.raises(WorkflowStoreError, match="own workflow"):
        _decision(case, principal=owner)


def test_approval_rejects_artifact_checksum_mismatch(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    with pytest.raises(WorkflowStoreError, match="artifact checksum"):
        _decision(case, artifact_checksum="sha256:other-artifact")


def test_approval_rejects_report_checksum_mismatch(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    with pytest.raises(WorkflowStoreError, match="report checksum"):
        _decision(case, report_checksum="sha256:other-report")


def test_approval_rejects_evidence_fingerprint_mismatch(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    with pytest.raises(WorkflowStoreError, match="evidence"):
        _decision(case, evidence_fingerprint="sha256:other-evidence")


def test_approval_rejects_stale_evidence(tmp_path: Path) -> None:
    case = _store_case(tmp_path, stale=True)
    with pytest.raises(WorkflowStoreError, match="stale"):
        _decision(case)


def test_approval_rejects_missing_sandbox_validation(tmp_path: Path) -> None:
    case = _store_case(tmp_path, report_overrides={"sandbox": None})
    with pytest.raises(WorkflowStoreError, match="sandbox"):
        _decision(case)


def test_approval_rejects_failed_sandbox_validation(tmp_path: Path) -> None:
    initial = _eligible_bundle()[2]
    failed = initial.sandbox.model_copy(update={"result": "failed"})
    case = _store_case(tmp_path, report_overrides={"sandbox": failed})
    with pytest.raises(WorkflowStoreError, match="sandbox"):
        _decision(case)


def test_approval_rejects_missing_migration_downgrade_evidence(tmp_path: Path) -> None:
    case = _store_case(
        tmp_path,
        report_overrides={"downgrade_executed": False, "rollback_status": "not_verified"},
    )
    with pytest.raises(WorkflowStoreError, match="downgrade"):
        _decision(case)


def test_approval_rejects_failed_or_partial_downgrade_verification(tmp_path: Path) -> None:
    case = _store_case(
        tmp_path,
        report_overrides={"downgrade_executed": True, "rollback_status": "failed"},
    )
    with pytest.raises(WorkflowStoreError, match="downgrade"):
        _decision(case)


def test_approval_rejects_missing_snapshot_recovery(tmp_path: Path) -> None:
    case = _store_case(tmp_path, report_overrides={"snapshot_recovery": None})
    with pytest.raises(WorkflowStoreError, match="snapshot"):
        _decision(case)


def test_approval_rejects_unverified_snapshot_recovery(tmp_path: Path) -> None:
    initial = _eligible_bundle()[2]
    unverified = initial.snapshot_recovery.model_copy(
        update={"restore_status": "verification_incomplete", "schema_match": False}
    )
    case = _store_case(tmp_path, report_overrides={"snapshot_recovery": unverified})
    with pytest.raises(WorkflowStoreError, match="snapshot"):
        _decision(case)


@pytest.mark.parametrize(
    "report_overrides",
    [
        {"blocking_reasons": ["policy blocker"], "eligible_for_review": False},
        {"missing_evidence": ["sandbox evidence"], "eligible_for_review": False},
    ],
)
def test_approval_rejects_blockers_or_incomplete_evidence(
    tmp_path: Path, report_overrides: dict[str, Any]
) -> None:
    case = _store_case(tmp_path, report_overrides=report_overrides)
    with pytest.raises(WorkflowStoreError, match="evidence|eligible"):
        _decision(case)


def test_approval_contract_does_not_require_target_identity_or_execute_sql(
    tmp_path: Path,
) -> None:
    case = _store_case(tmp_path)
    result = _decision(case)
    loaded = get_workflow(
        case.settings, case.detail.id, engine=case.engine, principal=_principal()
    )
    assert result.decision == "approved"
    assert not hasattr(result, "target_identity")
    assert loaded.report.applied is False
    assert loaded.artifact_applied is False
    assert loaded.state == "approved_for_target_setup"


def test_approval_persists_a_complete_audit_event(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    result = _decision(case)
    loaded = get_workflow(
        case.settings, case.detail.id, engine=case.engine, principal=_principal()
    )
    decision_events = [
        event for event in loaded.audit_events if event.event_type == "review_approved"
    ]
    assert len(decision_events) == 1
    assert result.reviewer_identity == "reviewer@example.test"
    assert result.created_at
    assert decision_events[0].detail["artifact_checksum"] == case.detail.artifact_checksum
    assert decision_events[0].detail["report_checksum"] == case.detail.report_checksum
    assert decision_events[0].detail["evidence_fingerprint"] == case.detail.evidence_fingerprint


def test_authenticated_approver_can_reject_with_a_reason(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    result = _decision(case, decision="rejected", reason="Risk is unacceptable.")
    assert result.decision == "rejected"
    assert result.workflow_state == "rejected"
    assert result.reason == "Risk is unacceptable."


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_rejection_requires_a_nonempty_reason(tmp_path: Path, reason: str | None) -> None:
    case = _store_case(tmp_path)
    with pytest.raises((WorkflowStoreError, ValueError), match="reason"):
        _decision(case, decision="rejected", reason=reason)


def test_rejection_records_reviewer_identity_and_timestamp(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    result = _decision(case, decision="rejected", reason="Needs redesign.")
    assert result.reviewer_identity == "reviewer@example.test"
    assert result.created_at


def test_rejection_is_bound_to_workflow_artifact_and_evidence(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    result = _decision(case, decision="rejected", reason="Unsafe.")
    assert result.workflow_id == case.detail.id
    assert result.artifact_checksum == case.detail.artifact_checksum
    assert result.report_checksum == case.detail.report_checksum
    assert result.evidence_fingerprint == case.detail.evidence_fingerprint


def test_rejection_persists_an_immutable_audit_event(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    _decision(case, decision="rejected", reason="Unsafe.")
    loaded = get_workflow(
        case.settings, case.detail.id, engine=case.engine, principal=_principal()
    )
    events = [event for event in loaded.audit_events if event.event_type == "review_rejected"]
    assert len(events) == 1
    assert events[0].detail["reviewer_identity"] == "reviewer@example.test"
    assert events[0].detail["reason"] == "Unsafe."


def test_rejection_sets_terminal_rejected_workflow_state(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    _decision(case, decision="rejected", reason="Unsafe.")
    loaded = get_workflow(
        case.settings, case.detail.id, engine=case.engine, principal=_principal()
    )
    assert loaded.state == "rejected"
    assert loaded.report.applied is False


def test_rejection_prevents_later_approval(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    _decision(case, decision="rejected", reason="Unsafe.")
    with pytest.raises(WorkflowStoreError, match="terminal|rejected|decision"):
        _decision(case, decision="approved")


def test_rejection_cannot_be_submitted_repeatedly(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    _decision(case, decision="rejected", reason="Unsafe.")
    with pytest.raises(WorkflowStoreError, match="already|duplicate|decision"):
        _decision(case, decision="rejected", reason="Duplicate.")


def test_rejection_does_not_execute_sql_or_touch_a_target(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    result = _decision(case, decision="rejected", reason="Unsafe.")
    loaded = get_workflow(
        case.settings, case.detail.id, engine=case.engine, principal=_principal()
    )
    assert result.decision == "rejected"
    assert loaded.artifact_applied is False
    assert loaded.report.applied is False
    assert case.settings.target_database_url is None


def test_approved_workflow_cannot_later_be_rejected(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    _decision(case, decision="approved")
    with pytest.raises(WorkflowStoreError, match="terminal|already|decision"):
        _decision(case, decision="rejected", reason="Changed mind.")


def test_rejected_workflow_cannot_later_be_approved(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    _decision(case, decision="rejected", reason="Unsafe.")
    with pytest.raises(WorkflowStoreError, match="terminal|rejected|decision"):
        _decision(case, decision="approved")


@pytest.mark.parametrize(
    "report_overrides,stale",
    [
        ({"eligible_for_review": False, "blocking_reasons": ["blocked"]}, False),
        ({}, True),
    ],
)
def test_blocked_or_stale_workflow_cannot_be_approved(
    tmp_path: Path, report_overrides: dict[str, Any], stale: bool
) -> None:
    case = _store_case(tmp_path, report_overrides=report_overrides, stale=stale)
    with pytest.raises(WorkflowStoreError, match="blocked|stale|eligible|evidence"):
        _decision(case)


def test_conflicting_decision_does_not_change_the_first_decision(tmp_path: Path) -> None:
    case = _store_case(tmp_path)
    first = _decision(case, decision="approved")
    with pytest.raises(WorkflowStoreError, match="terminal|already|decision"):
        _decision(case, decision="rejected", reason="Conflicting.")
    loaded = get_workflow(
        case.settings, case.detail.id, engine=case.engine, principal=_principal()
    )
    assert loaded.state == "approved_for_target_setup"
    assert first.decision == "approved"


def test_decision_model_has_target_independent_semantic_values() -> None:
    review_request = getattr(workflow_schema, "ReviewDecisionRequest", None)
    assert review_request is not None, "target-independent review request schema is not implemented"
    assert "target_identity" not in review_request.model_fields
    assert review_request.model_fields["decision"].annotation.__args__ == (
        "approved",
        "rejected",
    )
    assert {
        "confirm",
        "artifact_checksum",
        "report_checksum",
        "evidence_fingerprint",
    } <= review_request.model_fields.keys()
    assert "approved" in workflow_schema.ApprovalDecision.__args__
    assert "rejected" in workflow_schema.ApprovalDecision.__args__
    assert "approved_for_target_setup" in workflow_schema.WorkflowState.__args__
    assert "rejected" in workflow_schema.WorkflowState.__args__
    assert hasattr(db_models, "WorkflowReviewDecision")


def test_review_decision_uniqueness_is_per_workflow_not_target_identity() -> None:
    review_model = getattr(db_models, "WorkflowReviewDecision", None)
    assert review_model is not None, (
        "target-independent WorkflowReviewDecision model is not implemented"
    )

    assert "target_identity" not in review_model.__table__.columns
    workflow_constraints = [
        constraint
        for constraint in review_model.__table__.constraints
        if getattr(constraint, "name", None) == "uq_review_decision_workflow"
    ]
    assert len(workflow_constraints) == 1
    assert {column.name for column in workflow_constraints[0].columns} == {"workflow_id"}


def _api_settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        app_database_url=database_url,
        sandbox_database_url=(
            "postgresql+psycopg://sandbox:unused@127.0.0.1:5433/sandbox_test_only"
        ),
        demo_database_url=(
            "postgresql+psycopg://demo:unused@127.0.0.1:5434/demo_test_only"
        ),
        target_database_url=None,
        target_execution_enabled=False,
        allow_app_migrations=False,
        auth_required=True,
        oidc_metadata_url="https://identity.example.test/.well-known/openid-configuration",
        oidc_client_id="schemapilot-test-client",
        oidc_client_secret="synthetic-test-secret-only",
        oidc_redirect_uri="http://localhost:8000/api/v1/auth/callback",
        auth_frontend_url="http://localhost:5175",
        auth_session_secret="phase-seven-synthetic-session-secret-0123456789",
        auth_cookie_secure=False,
        auth_admin_roles="admin",
        auth_engineer_roles="engineer",
        auth_approver_roles="approver",
        auth_viewer_roles="viewer",
        auth_team_groups="team",
    )


@pytest.fixture
def review_api(tmp_path: Path):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'review-api.db'}"
    settings = _api_settings(database_url)
    engine = create_engine(database_url)
    Base.metadata.create_all(engine)
    proposal, assessment, report, rollback = _eligible_bundle()
    workflow = persist_workflow(
        settings,
        proposal=proposal,
        assessment=assessment,
        report=report,
        rollback=rollback,
        principal=_principal("engineer-owner", ("engineer",)),
        visibility="shared",
        engine=engine,
    )
    app = create_app(settings)

    @app.get("/__phase7_test__/session/{role}")
    def install_synthetic_principal(role: str, request: Request) -> dict[str, str]:
        request.session["user"] = {
            "identity": f"synthetic-{role}-reviewer",
            "roles": [role],
            "groups": ["team"],
        }
        request.session["csrf_token"] = "synthetic-phase7-csrf-token"
        return {"csrf_token": "synthetic-phase7-csrf-token"}

    with TestClient(app) as client:
        yield client, workflow
    engine.dispose()


def _review_body(workflow: Any, decision: str = "approved", **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "decision": decision,
        "confirm": True,
        "artifact_checksum": workflow.artifact_checksum,
        "report_checksum": workflow.report_checksum,
        "evidence_fingerprint": workflow.evidence_fingerprint,
    }
    if decision == "rejected":
        body["reason"] = "The proposed migration is unsafe."
    body.update(overrides)
    return body


def _api_post(
    client: TestClient,
    workflow_id: str,
    body: dict[str, Any],
    role: str | None = "approver",
) -> Any:
    headers: dict[str, str] = {}
    if role is not None:
        client.get(f"/__phase7_test__/session/{role}")
        headers["X-CSRF-Token"] = "synthetic-phase7-csrf-token"
    return client.post(
        f"/api/v1/workflows/{workflow_id}/review-decision",
        json=body,
        headers=headers,
    )


def test_review_api_requires_authentication(review_api: Any) -> None:
    client, workflow = review_api
    response = _api_post(client, workflow.id, _review_body(workflow), role=None)
    assert response.status_code == 401
    assert response.json()["detail"]["error"] == "authentication_required"


def test_review_api_requires_approver_role(review_api: Any) -> None:
    client, workflow = review_api
    response = _api_post(client, workflow.id, _review_body(workflow), role="engineer")
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "permission_denied"


def test_review_api_accepts_valid_approval_without_target_identity(review_api: Any) -> None:
    client, workflow = review_api
    response = _api_post(client, workflow.id, _review_body(workflow))
    assert response.status_code == 200
    assert response.json()["decision"] == "approved"
    assert response.json()["workflow_state"] == "approved_for_target_setup"
    assert response.json()["reviewer_identity"] == "synthetic-approver-reviewer"
    assert "target_identity" not in response.json()


def test_review_api_does_not_accept_request_body_reviewer_identity(review_api: Any) -> None:
    client, workflow = review_api
    response = _api_post(
        client,
        workflow.id,
        _review_body(workflow, reviewer_identity="forged-approver"),
    )
    assert response.status_code == 422
    assert "review-decision" not in response.text.lower() or "forged-approver" not in response.text


def test_review_api_accepts_rejection_with_reason(review_api: Any) -> None:
    client, workflow = review_api
    response = _api_post(client, workflow.id, _review_body(workflow, "rejected"))
    assert response.status_code == 200
    assert response.json()["decision"] == "rejected"
    assert response.json()["workflow_state"] == "rejected"
    assert response.json()["reviewer_identity"] == "synthetic-approver-reviewer"


def test_review_api_rejects_missing_rejection_reason(review_api: Any) -> None:
    client, workflow = review_api
    response = _api_post(
        client,
        workflow.id,
        _review_body(workflow, "rejected", reason="   "),
    )
    assert response.status_code == 422


def test_review_api_returns_safe_not_found_for_unknown_workflow(review_api: Any) -> None:
    client, workflow = review_api
    response = _api_post(client, "workflow-does-not-exist", _review_body(workflow))
    assert response.status_code == 404
    assert response.json().get("detail") == {"error": "workflow_not_found"}
    assert "sqlite" not in response.text.lower()


@pytest.mark.parametrize(
    "overrides",
    [
        {"evidence_fingerprint": "sha256:stale"},
        {"artifact_checksum": "sha256:mismatch"},
        {"report_checksum": "sha256:mismatch"},
    ],
)
def test_review_api_rejects_stale_or_mismatched_package(
    review_api: Any, overrides: dict[str, str]
) -> None:
    client, workflow = review_api
    response = _api_post(client, workflow.id, _review_body(workflow, **overrides))
    assert response.status_code == 409
    assert response.json()["detail"]["error"] in {
        "stale_review_evidence",
        "artifact_checksum_mismatch",
        "report_checksum_mismatch",
    }
    assert "sqlite" not in response.text.lower()


def test_review_api_prevents_duplicate_or_conflicting_decisions(review_api: Any) -> None:
    client, workflow = review_api
    first = _api_post(client, workflow.id, _review_body(workflow, "rejected"))
    assert first.status_code == 200
    second = _api_post(client, workflow.id, _review_body(workflow, "approved"))
    assert second.status_code == 409
    assert second.json()["detail"]["error"] in {"decision_already_recorded", "workflow_terminal"}


def test_review_decision_is_retrievable_from_audit_history(review_api: Any) -> None:
    client, workflow = review_api
    decision = _api_post(client, workflow.id, _review_body(workflow))
    assert decision.status_code == 200
    audit = client.get(f"/api/v1/workflows/{workflow.id}/audit")
    assert audit.status_code == 200
    events = audit.json()["events"]
    assert any(event["event_type"] == "review_approved" for event in events)


# PostgreSQL concurrency contract for Phase 7F: issue approve and reject from
# separate transactions/workers against one eligible workflow; assert exactly
# one immutable decision commits, the loser receives a conflict, one audit event
# exists, and the terminal workflow state matches the committed decision. Do
# not treat SQLite transaction behaviour as proof of this guarantee.
