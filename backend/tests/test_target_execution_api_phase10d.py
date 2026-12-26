"""Phase 10D tests for the protected, preflight-only target API."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import Settings
from app.main import create_app
from app.services.target_inspector import TargetInspectionError
from app.services.workflow_store import WorkflowStoreError
from fastapi import Request
from fastapi.testclient import TestClient
from tests.test_workflow_review_phase7 import _decision, _store_case
from tests.test_workflow_store import _principal

TARGET_IDENTITY = "synthetic-target-identity"
WORKFLOW_ID = "phase10d-workflow"
MIGRATION_ID = "sp10dabcdef1234"
ARTIFACT_CHECKSUM = "sha256:artifact-10d"
REPORT_CHECKSUM = "sha256:report-10d"
EVIDENCE_FINGERPRINT = "sha256:evidence-10d"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "auth_required": True,
        "oidc_metadata_url": "https://identity.example.test/.well-known/openid-configuration",
        "oidc_client_id": "phase10d-test-client",
        "oidc_client_secret": "synthetic-phase10d-only-secret",
        "oidc_redirect_uri": "http://localhost:8000/api/v1/auth/callback",
        "auth_session_secret": "phase10d-only-session-secret-at-least-32-characters",
        "auth_cookie_secure": False,
        "auth_approver_roles": "approver",
        "auth_admin_roles": "admin",
        "target_execution_enabled": False,
        "allow_app_migrations": False,
        "target_database_url": (
            "postgresql+psycopg://schemapilot_target_inspector@127.0.0.1:5436/"
            "schemapilot_target"
        ),
        "app_database_url": "postgresql+psycopg://app@127.0.0.1:5432/schemapilot",
        "demo_database_url": (
            "postgresql+psycopg://demo@127.0.0.1:5434/schemapilot_bookstore"
        ),
        "sandbox_database_url": (
            "postgresql+psycopg://sandbox@127.0.0.1:5433/schemapilot_sandbox"
        ),
    }
    values.update(overrides)
    return Settings(**values)


def _context() -> SimpleNamespace:
    approval = SimpleNamespace(
        migration_id=MIGRATION_ID,
        artifact_checksum=ARTIFACT_CHECKSUM,
        report_checksum=REPORT_CHECKSUM,
        target_identity=TARGET_IDENTITY,
        decision="recorded",
    )
    workflow = SimpleNamespace(
        id=WORKFLOW_ID,
        source_id="bookstore-demo",
        migration_id=MIGRATION_ID,
        artifact_checksum=ARTIFACT_CHECKSUM,
        report_checksum=REPORT_CHECKSUM,
        evidence_fingerprint=EVIDENCE_FINGERPRINT,
        schema_fingerprint="sha256:schema-10d",
        state="approved_for_target_setup",
        report_stale=False,
        eligible_for_review=True,
        rollback_status="exact_restoration",
        approvals=[approval],
        report=SimpleNamespace(
            migration_id=MIGRATION_ID,
            source_id="bookstore-demo",
            artifact_checksum=ARTIFACT_CHECKSUM,
            blocking_reasons=[],
            missing_evidence=[],
            rollback_status="exact_restoration",
            downgrade_executed=True,
            snapshot_recovery=SimpleNamespace(
                checkpoint_id="phase10d-checkpoint",
                backup_status="verified",
                restore_status="restore_verified",
                schema_match=True,
                data_match=True,
                baseline_schema_fingerprint="sha256:schema-10d",
                restored_schema_fingerprint="sha256:schema-10d",
                baseline_data_fingerprint="sha256:data-10d",
                restored_data_fingerprint="sha256:data-10d",
            ),
            eligible_for_review=True,
            sandbox=SimpleNamespace(
                result="passed",
                upgrade_applied=True,
                migration_id=MIGRATION_ID,
                artifact_checksum=ARTIFACT_CHECKSUM,
                checks=[],
            ),
        ),
    )
    review_decision = SimpleNamespace(
        workflow_id=WORKFLOW_ID,
        migration_id=MIGRATION_ID,
        decision="approved",
        workflow_state="approved_for_target_setup",
        artifact_checksum=ARTIFACT_CHECKSUM,
        report_checksum=REPORT_CHECKSUM,
        evidence_fingerprint=EVIDENCE_FINGERPRINT,
    )
    return SimpleNamespace(workflow=workflow, review_decision=review_decision)


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, SimpleNamespace]:
    context = _context()

    def load_context(_settings: Settings, workflow_id: str, **_kwargs: object) -> SimpleNamespace:
        if workflow_id != WORKFLOW_ID:
            raise WorkflowStoreError("workflow_not_found", "The workflow was not found.")
        return context

    monkeypatch.setattr(
        "app.api.workflows.get_target_execution_context",
        load_context,
        raising=False,
    )
    monkeypatch.setattr(
        "app.api.workflows.validate_target_configuration",
        lambda *_args, **_kwargs: SimpleNamespace(expected_identity=TARGET_IDENTITY),
        raising=False,
    )
    monkeypatch.setattr(
        "app.api.workflows.load_verified_artifact",
        lambda *_args, **_kwargs: SimpleNamespace(
            migration_id=MIGRATION_ID,
            checksum=ARTIFACT_CHECKSUM,
            source_id="bookstore-demo",
        ),
        raising=False,
    )
    monkeypatch.setattr(
        "app.api.workflows.report_checksum",
        lambda _report: REPORT_CHECKSUM,
    )
    app = create_app(_settings())

    @app.get("/__phase10d_test__/session/{role}")
    def install_session(role: str, request: Request) -> dict[str, bool]:
        request.session["user"] = {
            "identity": f"{role}-reviewer@example.test",
            "roles": [role],
        }
        return {"ok": True}

    return TestClient(app), context


def _signed_in(client: TestClient, role: str) -> None:
    assert client.get(f"/__phase10d_test__/session/{role}").status_code == 200


def _endpoint_url(workflow_id: str = WORKFLOW_ID) -> str:
    return f"/api/v1/workflows/{workflow_id}/target-execution-preflight"


def test_unauthenticated_request_is_rejected(endpoint: tuple[TestClient, SimpleNamespace]) -> None:
    client, _context_value = endpoint

    response = client.get(_endpoint_url())

    assert response.status_code == 401
    assert response.json()["detail"]["error"] == "authentication_required"


def test_authentication_unavailable_fails_closed() -> None:
    client = TestClient(create_app(Settings(auth_required=False)))

    response = client.get(_endpoint_url())

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "authentication_unavailable"


def test_engineer_without_approver_or_admin_role_is_denied(
    endpoint: tuple[TestClient, SimpleNamespace],
) -> None:
    client, _context_value = endpoint
    _signed_in(client, "engineer")

    response = client.get(_endpoint_url())

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "permission_denied"


@pytest.mark.parametrize("role", ["approver", "admin"])
def test_approver_and_admin_can_evaluate_eligible_workflow(
    endpoint: tuple[TestClient, SimpleNamespace],
    role: str,
) -> None:
    client, _context_value = endpoint
    _signed_in(client, role)

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    body = response.json()
    assert body["workflow_id"] == WORKFLOW_ID
    assert body["preflight_status"] == "satisfied"
    assert body["target_execution_enabled"] is False
    assert body["migration_applied"] is False
    assert body["execution_performed"] is False
    assert body["rejection_code"] is None
    assert TARGET_IDENTITY not in response.text
    assert "postgresql" not in response.text


def test_missing_workflow_returns_not_found(
    endpoint: tuple[TestClient, SimpleNamespace],
) -> None:
    client, _context_value = endpoint
    _signed_in(client, "approver")

    response = client.get(_endpoint_url("missing-workflow"))

    assert response.status_code == 404
    assert response.json()["detail"]["error"] == "workflow_not_found"


def test_invalid_target_configuration_blocks_preflight(
    endpoint: tuple[TestClient, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _context_value = endpoint
    _signed_in(client, "approver")

    def invalid_configuration(*_args: Any, **_kwargs: Any) -> None:
        raise TargetInspectionError("target_configuration_invalid")

    monkeypatch.setattr(
        "app.api.workflows.validate_target_configuration",
        invalid_configuration,
    )

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "target_identity_rejected"


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        (lambda context: setattr(context, "review_decision", None), "approval_required"),
        (
            lambda context: setattr(context.review_decision, "decision", "rejected"),
            "approval_rejected",
        ),
        (
            lambda context: setattr(context.workflow, "report_stale", True),
            "stale_or_ineligible",
        ),
        (
            lambda context: setattr(
                context.workflow.approvals[0], "artifact_checksum", "sha256:wrong-artifact"
            ),
            "artifact_checksum_mismatch",
        ),
        (
            lambda context: setattr(
                context.workflow.approvals[0], "report_checksum", "sha256:wrong-report"
            ),
            "report_checksum_mismatch",
        ),
        (
            lambda context: setattr(
                context.workflow.approvals[0], "target_identity", "other-target"
            ),
            "target_identity_mismatch",
        ),
        (
            lambda context: setattr(
                context.workflow.approvals[0], "migration_id", "sp-other"
            ),
            "approval_binding_mismatch",
        ),
        (
            lambda context: setattr(context.workflow, "state", "rejected"),
            "approval_binding_mismatch",
        ),
        (
            lambda context: setattr(context.workflow.report, "sandbox", None),
            "sandbox_evidence_missing",
        ),
        (
            lambda context: setattr(
                context.workflow.report, "rollback_status", "not_verified"
            ),
            "rollback_not_verified",
        ),
        (
            lambda context: setattr(
                context.workflow.report, "blocking_reasons", ["policy_blocked"]
            ),
            "policy_or_evidence_blocked",
        ),
        (
            lambda context: setattr(
                context.workflow.report,
                "sandbox",
                SimpleNamespace(
                    result="passed",
                    upgrade_applied=True,
                    migration_id=MIGRATION_ID,
                    artifact_checksum=ARTIFACT_CHECKSUM,
                    checks=[SimpleNamespace(name="row_nulls", status="not_run")],
                ),
            ),
            "policy_or_evidence_blocked",
        ),
    ],
)
def test_persisted_blockers_return_safe_preflight_result(
    endpoint: tuple[TestClient, SimpleNamespace],
    mutation: Any,
    expected_code: str,
) -> None:
    client, context = endpoint
    _signed_in(client, "approver")
    mutation(context)

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    body = response.json()
    assert body["preflight_status"] == "blocked"
    assert body["rejection_code"] == expected_code
    assert body["migration_applied"] is False
    assert body["execution_performed"] is False


def test_review_decision_binding_mismatch_blocks_preflight(
    endpoint: tuple[TestClient, SimpleNamespace],
) -> None:
    client, context = endpoint
    _signed_in(client, "approver")
    context.review_decision.evidence_fingerprint = "sha256:wrong-evidence"

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "evidence_fingerprint_mismatch"


@pytest.mark.parametrize(
    ("field", "value", "expected_code"),
    [
        ("workflow_id", "other-workflow", "approval_binding_mismatch"),
        ("migration_id", "sp-other", "approval_binding_mismatch"),
        ("artifact_checksum", "sha256:wrong-artifact", "artifact_checksum_mismatch"),
        ("report_checksum", "sha256:wrong-report", "report_checksum_mismatch"),
    ],
)
def test_review_decision_is_bound_to_workflow_artifact_and_report(
    endpoint: tuple[TestClient, SimpleNamespace],
    field: str,
    value: str,
    expected_code: str,
) -> None:
    client, context = endpoint
    _signed_in(client, "approver")
    setattr(context.review_decision, field, value)

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == expected_code


def test_client_submitted_approval_values_cannot_override_persisted_records(
    endpoint: tuple[TestClient, SimpleNamespace],
) -> None:
    client, context = endpoint
    _signed_in(client, "approver")
    context.workflow.approvals = []

    response = client.get(
        _endpoint_url()
        + "?approval_present=true&target_identity=synthetic-target-identity"
        "&artifact_checksum=sha256:artifact-10d&report_checksum=sha256:report-10d"
    )

    assert response.status_code == 200
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "approval_required"


def test_preflight_success_does_not_execute_target_sql(
    endpoint: tuple[TestClient, SimpleNamespace],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _context_value = endpoint
    _signed_in(client, "approver")

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("preflight attempted target SQL execution")

    monkeypatch.setattr("app.api.workflows.apply_target_migration", forbidden, raising=False)
    monkeypatch.setattr("app.services.target_inspector.inspect_target", forbidden)

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    assert response.json()["preflight_status"] == "satisfied"
    assert response.json()["migration_applied"] is False
    assert response.json()["execution_performed"] is False


def test_workflow_store_returns_persisted_review_and_evidence_context(
    tmp_path: Any,
) -> None:
    from app.services.workflow_store import get_target_execution_context

    case = _store_case(tmp_path)
    _decision(case)

    context = get_target_execution_context(
        case.settings,
        case.detail.id,
        principal=_principal(),
        engine=case.engine,
    )

    assert context.workflow.id == case.detail.id
    assert context.review_decision is not None
    assert context.review_decision.decision == "approved"
    assert context.review_decision.artifact_checksum == context.workflow.artifact_checksum
    assert context.review_decision.report_checksum == context.workflow.report_checksum
    assert context.review_decision.evidence_fingerprint == context.workflow.evidence_fingerprint


@pytest.mark.parametrize(
    ("field", "value", "expected_code"),
    [
        ("downgrade_executed", False, "rollback_not_verified"),
        ("snapshot_recovery", None, "snapshot_recovery_not_verified"),
        (
            "snapshot_recovery",
            SimpleNamespace(
                checkpoint_id="phase10d-checkpoint",
                backup_status="verified",
                restore_status="restore_verified",
                schema_match=True,
                data_match=False,
                baseline_schema_fingerprint="sha256:schema-10d",
                restored_schema_fingerprint="sha256:schema-10d",
                baseline_data_fingerprint="sha256:data-10d",
                restored_data_fingerprint="sha256:other-data",
            ),
            "snapshot_recovery_not_verified",
        ),
    ],
)
def test_incomplete_downgrade_or_checkpoint_evidence_blocks_preflight(
    endpoint: tuple[TestClient, SimpleNamespace],
    field: str,
    value: object,
    expected_code: str,
) -> None:
    client, context = endpoint
    _signed_in(client, "approver")
    setattr(context.workflow.report, field, value)

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == expected_code


def test_rejected_persisted_review_decision_blocks_preflight(
    endpoint: tuple[TestClient, SimpleNamespace],
) -> None:
    client, context = endpoint
    _signed_in(client, "approver")
    context.review_decision.decision = "rejected"

    response = client.get(_endpoint_url())

    assert response.status_code == 200
    assert response.json()["preflight_status"] == "blocked"
    assert response.json()["rejection_code"] == "approval_rejected"
