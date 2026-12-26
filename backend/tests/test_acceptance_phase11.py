"""Phase 11 acceptance gates for reconciliation without live target apply.

These tests are mocked or in-memory. They do not connect to a target database
and must not enable SCHEMAPILOT_TARGET_EXECUTION_ENABLED.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from app.core.config import Settings
from app.db.session import get_db
from app.main import create_app
from app.services.reconciliation import ExecutionOutcome, ReconciliationResult, reconcile_execution
from app.services.reconciliation_audit import record_reconciliation_audit
from app.services.target_backup import sanitize_backup_metadata
from fastapi import Request
from fastapi.testclient import TestClient

from tests.test_reconciliation_phase11 import _ledger, _snapshot


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_name": "SchemaPilot",
        "api_v1_prefix": "/api/v1",
        "target_execution_enabled": False,
        "allow_app_migrations": False,
        "authentication_available": False,
        "auth_required": False,
    }
    values.update(overrides)
    return Settings.model_construct(**values)


def _auth_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "auth_required": True,
        "auth_provider": "demo",
        "auth_demo_username": "demo",
        "auth_demo_password": "demo-local-only",
        "auth_demo_display_name": "Demo User",
        "auth_demo_roles": "admin,engineer,approver,viewer",
        "auth_frontend_url": "http://localhost:5175",
        "auth_session_secret": "phase11-only-session-secret-at-least-32-characters",
        "auth_cookie_secure": False,
        "auth_team_groups": "schemapilot-team",
        "target_execution_enabled": False,
        "allow_app_migrations": False,
    }
    values.update(overrides)
    return Settings(**values)


def test_reconcile_outcomes_map_committed_not_committed_and_manual() -> None:
    """Acceptance: reconcile classifies the three Phase 11 outcomes."""

    committed = reconcile_execution(
        target_reference="target_abcdefghijklmnop",
        workflow_id="wf-1",
        migration_id="sp0123456789ab",
        inspect_snapshot=lambda _ref: _snapshot("after"),
        fetch_ledger=lambda **_kwargs: _ledger(outcome="succeeded"),
    )
    assert committed.outcome == ExecutionOutcome.RECONCILED_COMMITTED
    assert committed.outcome.value == "reconciled_committed"

    not_committed = reconcile_execution(
        target_reference="target_abcdefghijklmnop",
        workflow_id="wf-1",
        migration_id="sp0123456789ab",
        baseline_schema_fingerprint="baseline",
        inspect_snapshot=lambda _ref: _snapshot("baseline"),
        fetch_ledger=lambda **_kwargs: None,
    )
    assert not_committed.outcome == ExecutionOutcome.RECONCILED_NOT_COMMITTED
    assert not_committed.outcome.value == "reconciled_not_committed"

    manual = reconcile_execution(
        target_reference="target_abcdefghijklmnop",
        workflow_id="wf-1",
        migration_id="sp0123456789ab",
        inspect_snapshot=lambda _ref: _snapshot("drifted"),
        fetch_ledger=lambda **_kwargs: _ledger(outcome="succeeded"),
    )
    assert manual.outcome == ExecutionOutcome.MANUAL_INTERVENTION
    assert manual.outcome.value == "manual_intervention"
    assert manual.reason is not None


def test_record_reconciliation_audit_requires_actor_identity() -> None:
    db = MagicMock()
    with pytest.raises(ValueError, match="actor_identity is required"):
        record_reconciliation_audit(
            db=db,
            workflow_id="wf-1",
            target_reference="target_abcdefghijklmnop",
            migration_id="sp0123456789ab",
            actor_identity="",
            outcome=ExecutionOutcome.RECONCILED_COMMITTED,
        )
    db.execute.assert_not_called()


def test_reconcile_route_registered_once_under_api_v1() -> None:
    client = TestClient(create_app(_settings()))
    paths = client.get("/openapi.json").json()["paths"]
    reconcile_paths = [path for path in paths if "/reconcile/" in path]
    assert reconcile_paths == ["/api/v1/reconcile/{workflow_id}"]
    assert "/api/v1/phase10j/reconcile/{workflow_id}" not in paths
    assert not any(path.startswith("/api/v1/phase10j/") for path in paths)
    methods = paths["/api/v1/reconcile/{workflow_id}"]
    assert "post" in methods


def test_reconcile_shaped_payload_redacts_secrets_via_existing_helper() -> None:
    """Reuse sanitize_backup_metadata for reconcile-shaped error payloads."""

    safe = sanitize_backup_metadata(
        {
            "outcome": "manual_intervention",
            "reason": (
                "inspect failed for postgresql://user:super-secret@127.0.0.1:5432/db"
            ),
            "password": "never-show",
            "identity_uuid": "never-show-uuid",
            "ledger_entry": {
                "workflow_id": "wf-1",
                "database_url": "postgresql+psycopg://app:secret@127.0.0.1/schemapilot",
            },
        }
    )
    serialized = json.dumps(safe)
    assert "super-secret" not in serialized
    assert "never-show" not in serialized
    assert "postgresql://" not in serialized
    assert "postgresql+psycopg://" not in serialized
    assert safe["outcome"] == "manual_intervention"
    assert safe["reason"] == "[redacted-connection-url]"
    assert "password" not in safe
    assert "identity_uuid" not in safe
    assert safe["ledger_entry"]["workflow_id"] == "wf-1"
    assert "database_url" not in safe["ledger_entry"]


def test_reconcile_endpoint_requires_authenticated_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auth-off mode must not invent an anonymous audit actor."""

    app = create_app(_settings())
    app.dependency_overrides[get_db] = lambda: MagicMock()
    client = TestClient(app)
    called: dict[str, Any] = {"audit": False}

    def _forbidden_audit(**_kwargs: object) -> int:
        called["audit"] = True
        raise AssertionError("audit must not run without an actor")

    monkeypatch.setattr("app.api.phase10j.record_reconciliation_audit", _forbidden_audit)
    response = client.post(
        "/api/v1/reconcile/wf-phase11",
        params={
            "target_reference": "target_abcdefghijklmnop",
            "migration_id": "sp0123456789ab",
        },
    )
    assert response.status_code == 401
    assert response.json()["detail"]["error"] == "authentication_required"
    assert called["audit"] is False


def test_reconcile_endpoint_records_actor_and_redacts_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(_auth_settings())
    csrf = "phase11-csrf-token-at-least-32-characters-long"

    @app.get("/__phase11_test__/session")
    def install_session(request: Request) -> dict[str, bool]:
        request.session["user"] = {
            "identity": "demo|reconciler",
            "scheme": "demo",
            "roles": ["approver"],
        }
        request.session["csrf_token"] = csrf
        return {"ok": True}

    fake_db = MagicMock()
    app.dependency_overrides[get_db] = lambda: fake_db

    secret_reason = "target mismatch postgresql://user:leak-me@127.0.0.1/db"
    ledger = _ledger(outcome="succeeded")

    def fake_reconcile(**_kwargs: object) -> ReconciliationResult:
        return ReconciliationResult(
            outcome=ExecutionOutcome.MANUAL_INTERVENTION,
            ledger_entry=ledger,
            reason=secret_reason,
        )

    captured: dict[str, Any] = {}

    def fake_audit(**kwargs: object) -> int:
        captured.update(kwargs)
        return 42

    monkeypatch.setattr("app.api.phase10j.reconcile_execution", fake_reconcile)
    monkeypatch.setattr("app.api.phase10j.record_reconciliation_audit", fake_audit)

    client = TestClient(app)
    assert client.get("/__phase11_test__/session").status_code == 200
    response = client.post(
        "/api/v1/reconcile/wf-phase11",
        params={
            "target_reference": ledger.target_reference,
            "migration_id": ledger.migration_id,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "manual_intervention"
    assert body["reason"] == "[redacted-connection-url]"
    assert "leak-me" not in json.dumps(body)
    assert captured["actor_identity"] == "demo|reconciler"
    assert captured["reason"] == "[redacted-connection-url]"
    assert captured["outcome"] == ExecutionOutcome.MANUAL_INTERVENTION
    fake_db.commit.assert_called_once()


def test_target_execution_remains_disabled_for_phase11_acceptance() -> None:
    client = TestClient(create_app(_settings()))
    health = client.get("/api/v1/health").json()
    assert health["target_execution_enabled"] is False
    assert "password" not in json.dumps(health).lower()
    assert "api_key" not in json.dumps(health).lower()
