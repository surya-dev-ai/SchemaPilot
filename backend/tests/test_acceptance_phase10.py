"""Phase 10 acceptance: controlled execution is implemented and fail-closed.

These tests do not enable SCHEMAPILOT_TARGET_EXECUTION_ENABLED permanently and
do not connect to the persistent target database.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.config import Settings
from app.main import create_app
from app.services.auth import AuthenticatedPrincipal
from app.services.target_execution import (
    TargetExecutionPreflight,
    TargetExecutionRejected,
    assert_target_execution_allowed,
)
from app.services.target_execution_ownership import (
    OWNERSHIP_SCRIPT_FILENAME,
    ownership_script_path,
    required_bookstore_ownership,
)
from app.services.target_reference import is_valid_target_reference
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
TARGET_SQL = REPO_ROOT / "docker" / "target"


def _preflight(**overrides: object) -> TargetExecutionPreflight:
    values: dict[str, object] = {
        "migration_id": "sp0123456789ab",
        "artifact_checksum": "sha256:" + ("a" * 64),
        "report_checksum": "sha256:" + ("b" * 64),
        "target_identity": "staging-target",
        "schema_fingerprint": "fingerprint-1",
        "rollback_status": "exact_restoration",
        "eligible_for_review": True,
        "report_stale": False,
        "policy_blocked": False,
        "missing_evidence": (),
        "not_run_checks": (),
        "sandbox_upgrade_passed": True,
        "downgrade_verified": True,
        "checkpoint_recovery_verified": True,
        "approval_present": True,
        "approval_target_identity": "staging-target",
        "approval_artifact_checksum": "sha256:" + ("a" * 64),
        "approval_report_checksum": "sha256:" + ("b" * 64),
        "authentication_available": True,
        "principal": None,
        "bookstore_ownership_status": "ready",
        "bookstore_ownership_detail": None,
    }
    values.update(overrides)
    return TargetExecutionPreflight(**values)  # type: ignore[arg-type]


def test_phase10_provisioning_scripts_are_versioned_and_not_in_init() -> None:
    for name in (
        "10g_execution_ledger_v1.sql",
        "10h_restricted_execution_v1.sql",
        "10i_atomic_execution_v1.sql",
        OWNERSHIP_SCRIPT_FILENAME,
    ):
        path = TARGET_SQL / name
        assert path.is_file(), f"missing {name}"
        assert path.parent == TARGET_SQL
        assert "init" not in path.parts


def test_phase10_ownership_contract_and_opaque_reference() -> None:
    requirement = required_bookstore_ownership()
    assert requirement.owner_role == "schemapilot_execution_owner"
    assert requirement.schema_name == "bookstore"
    assert ownership_script_path(REPO_ROOT).name == OWNERSHIP_SCRIPT_FILENAME
    assert is_valid_target_reference("target_" + ("c" * 16))
    assert not is_valid_target_reference("schemapilot_target")


def test_phase10_execution_routes_exist_and_default_is_fail_closed() -> None:
    settings = Settings(target_execution_enabled=False, allow_app_migrations=False)
    assert settings.target_execution_enabled is False
    client = TestClient(create_app(settings))
    paths = set(client.app.openapi()["paths"])
    assert "/api/v1/workflows/{workflow_id}/target-execution" in paths
    assert "/api/v1/workflows/{workflow_id}/target-execution-preflight" in paths
    with pytest.raises(TargetExecutionRejected) as exc:
        assert_target_execution_allowed(settings, _preflight())
    assert exc.value.code == "target_execution_disabled"


def test_phase10_allow_gate_requires_ownership_ready_when_enabled() -> None:
    settings = Settings.model_construct(
        target_execution_enabled=True,
        authentication_available=True,
        target_database_url="postgresql+psycopg://u:p@127.0.0.1:5436/schemapilot_target",
        app_database_url="postgresql+psycopg://u:p@127.0.0.1:5435/schemapilot",
        sandbox_database_url="postgresql+psycopg://u:p@127.0.0.1:5433/schemapilot_sandbox",
        demo_database_url="postgresql+psycopg://u:p@127.0.0.1:5434/schemapilot_bookstore",
        auth_admin_roles="admin",
        auth_approver_roles="approver",
    )
    principal = AuthenticatedPrincipal(
        identity="oidc|approver-1",
        scheme="oidc",
        roles=("approver",),
    )
    with pytest.raises(TargetExecutionRejected) as exc:
        assert_target_execution_allowed(
            settings,
            _preflight(principal=principal, bookstore_ownership_status="not_checked"),
        )
    assert exc.value.code == "bookstore_ownership_not_ready"
