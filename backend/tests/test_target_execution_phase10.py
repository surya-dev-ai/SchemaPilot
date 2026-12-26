"""Phase 10B RED tests for target execution preflight gates.

These tests use synthetic settings and principals only. They never connect to
the live target or execute SQL.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from app.core.config import (
    Settings,
    UnsafeDatabaseConfigurationError,
    require_app_migration_database,
)
from app.services.auth import AuthenticatedPrincipal
from app.services.target_execution import (
    TargetExecutionPreflight,
    TargetExecutionRejected,
    assert_target_execution_allowed,
    assert_target_execution_preconditions,
)

APP_URL = "postgresql+psycopg://app:fake@localhost:5432/schemapilot"
DEMO_URL = "postgresql+psycopg://demo:fake@localhost:5434/schemapilot_bookstore"
SANDBOX_URL = "postgresql+psycopg://sandbox:fake@localhost:5433/schemapilot_sandbox"
TARGET_URL = "postgresql+psycopg://target:fake@127.0.0.1:5436/schemapilot_target"


@pytest.fixture
def eligible_settings() -> Settings:
    return Settings.model_construct(
        target_execution_enabled=True,
        authentication_available=True,
        target_database_url=TARGET_URL,
        app_database_url=APP_URL,
        demo_database_url=DEMO_URL,
        sandbox_database_url=SANDBOX_URL,
        auth_admin_roles="admin",
        auth_approver_roles="approver",
    )


@pytest.fixture
def verified_approver() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity="phase10-reviewer@example.test",
        scheme="oidc",
        roles=("approver",),
    )


@pytest.fixture
def valid_preflight(
    verified_approver: AuthenticatedPrincipal,
) -> TargetExecutionPreflight:
    return TargetExecutionPreflight(
        migration_id="sp10abcdef1234",
        artifact_checksum="sha256:artifact-1",
        report_checksum="sha256:report-1",
        target_identity="dedicated-target-1",
        schema_fingerprint="schema-fingerprint-1",
        rollback_status="exact_restoration",
        eligible_for_review=True,
        report_stale=False,
        policy_blocked=False,
        missing_evidence=(),
        not_run_checks=(),
        sandbox_upgrade_passed=True,
        downgrade_verified=True,
        checkpoint_recovery_verified=True,
        approval_present=True,
        approval_target_identity="dedicated-target-1",
        approval_artifact_checksum="sha256:artifact-1",
        approval_report_checksum="sha256:report-1",
        authentication_available=True,
        principal=verified_approver,
        bookstore_ownership_status="ready",
        bookstore_ownership_detail=None,
    )


def _assert_rejected(
    settings: Settings,
    preflight: TargetExecutionPreflight,
    expected_code: str,
) -> None:
    with pytest.raises(TargetExecutionRejected) as exc:
        assert_target_execution_allowed(settings, preflight)
    assert exc.value.code == expected_code


def test_disabled_target_execution_is_rejected(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    eligible_settings.target_execution_enabled = False

    _assert_rejected(eligible_settings, valid_preflight, "target_execution_disabled")


@pytest.mark.parametrize(
    ("settings_auth_available", "preflight_auth_available", "principal"),
    [
        (False, True, "verified"),
        (True, True, "missing"),
    ],
)
def test_missing_or_unavailable_oidc_authentication_is_rejected(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
    verified_approver: AuthenticatedPrincipal,
    settings_auth_available: bool,
    preflight_auth_available: bool,
    principal: str,
) -> None:
    eligible_settings.authentication_available = settings_auth_available
    principal_value = verified_approver if principal != "missing" else None
    if principal == "missing":
        principal_value = None
    preflight = replace(
        valid_preflight,
        authentication_available=preflight_auth_available,
        principal=principal_value,
    )

    _assert_rejected(eligible_settings, preflight, "authentication_unavailable")


def test_missing_target_configuration_is_rejected(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    eligible_settings.target_database_url = None

    _assert_rejected(eligible_settings, valid_preflight, "target_not_configured")


def test_authenticated_principal_without_approver_or_admin_role_is_rejected(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    unprivileged_principal = AuthenticatedPrincipal(
        identity="phase10-engineer@example.test",
        scheme="oidc",
        roles=("engineer",),
    )
    preflight = replace(valid_preflight, principal=unprivileged_principal)

    _assert_rejected(eligible_settings, preflight, "approver_required")


def test_configured_admin_principal_can_pass_preflight(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    admin = AuthenticatedPrincipal(
        identity="phase10-admin@example.test",
        scheme="oidc",
        roles=("admin",),
    )
    preflight = replace(valid_preflight, principal=admin)

    assert assert_target_execution_allowed(eligible_settings, preflight) is None


@pytest.mark.parametrize("aliased_url", [APP_URL, DEMO_URL, SANDBOX_URL])
def test_target_url_aliasing_protected_database_is_rejected(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
    aliased_url: str,
) -> None:
    eligible_settings.target_database_url = aliased_url

    _assert_rejected(eligible_settings, valid_preflight, "target_identity_rejected")


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"report_stale": True}, "stale_or_ineligible"),
        ({"eligible_for_review": False}, "stale_or_ineligible"),
        ({"policy_blocked": True}, "policy_or_evidence_blocked"),
        ({"missing_evidence": ("sandbox_upgrade",)}, "policy_or_evidence_blocked"),
        ({"not_run_checks": ("foreign_keys",)}, "policy_or_evidence_blocked"),
        ({"rollback_status": "not_verified"}, "rollback_not_verified"),
        ({"rollback_status": "unsupported"}, "rollback_not_verified"),
        ({"sandbox_upgrade_passed": False}, "sandbox_evidence_missing"),
        ({"approval_present": False}, "approval_required"),
        ({"approval_target_identity": "other-target"}, "target_identity_mismatch"),
        ({"approval_artifact_checksum": "sha256:other"}, "artifact_checksum_mismatch"),
        ({"approval_report_checksum": "sha256:other"}, "report_checksum_mismatch"),
    ],
)
def test_evidence_rollback_and_approval_blockers_are_rejected(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
    overrides: dict[str, object],
    code: str,
) -> None:
    preflight = replace(valid_preflight, **overrides)

    _assert_rejected(eligible_settings, preflight, code)


def test_complete_preflight_passes_without_executing_database_work(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    result = assert_target_execution_allowed(eligible_settings, valid_preflight)

    assert result is None


def test_non_oidc_principal_with_approver_role_is_rejected(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    non_oidc_principal = AuthenticatedPrincipal(
        identity="phase10-demo-user@example.test",
        scheme="demo",
        roles=("approver",),
    )

    _assert_rejected(
        eligible_settings,
        replace(valid_preflight, principal=non_oidc_principal),
        "authentication_unavailable",
    )


@pytest.mark.parametrize("role", ["engineer", "viewer"])
def test_non_approver_roles_cannot_satisfy_execution_authorization(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
    role: str,
) -> None:
    principal = AuthenticatedPrincipal(
        identity=f"phase10-{role}@example.test",
        scheme="oidc",
        roles=(role,),
    )

    _assert_rejected(
        eligible_settings,
        replace(valid_preflight, principal=principal),
        "approver_required",
    )


def test_disabled_application_migrations_remain_blocked_without_gating_target_policy(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    eligible_settings.allow_app_migrations = False

    # The target policy is distinct from application Alembic migrations.
    # Passing target authorization must not change or invoke the app migration gate.
    assert assert_target_execution_allowed(eligible_settings, valid_preflight) is None
    assert eligible_settings.allow_app_migrations is False
    with pytest.raises(UnsafeDatabaseConfigurationError):
        require_app_migration_database(eligible_settings)


@pytest.mark.parametrize("status", ["not_checked", "not_ready"])
def test_enabled_execution_requires_bookstore_ownership_ready(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
    status: str,
) -> None:
    preflight = replace(
        valid_preflight,
        bookstore_ownership_status=status,
        bookstore_ownership_detail="ownership probe detail",
    )

    _assert_rejected(eligible_settings, preflight, "bookstore_ownership_not_ready")


def test_preconditions_skip_ownership_when_execution_disabled_path(
    eligible_settings: Settings,
    valid_preflight: TargetExecutionPreflight,
) -> None:
    """Evidence preflight uses preconditions and must not require ownership."""

    eligible_settings.target_execution_enabled = False
    preflight = replace(
        valid_preflight,
        bookstore_ownership_status="not_checked",
        bookstore_ownership_detail="not inspected",
    )

    assert assert_target_execution_preconditions(eligible_settings, preflight) is None
    _assert_rejected(eligible_settings, preflight, "target_execution_disabled")
