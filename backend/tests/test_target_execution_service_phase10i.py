"""Phase 10I controlled execution API safety tests (RED first)."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from app.core.config import Settings
from app.main import create_app
from app.services.auth import AuthenticatedPrincipal
from app.services.target_execution_service import (
    ControlledExecutionError,
    _inspect_bookstore_ownership_for_execution,
    _typed_operations,
    _validate_execution_endpoint,
    _verify_backup,
    execute_approved_workflow,
)
from fastapi import Request
from fastapi.testclient import TestClient


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "auth_required": True,
        "oidc_metadata_url": "https://id.example.test/.well-known/openid-configuration",
        "oidc_client_id": "phase10i-only",
        "oidc_client_secret": "synthetic-phase10i-test-secret",
        "oidc_redirect_uri": "http://localhost:8000/api/v1/auth/callback",
        "auth_session_secret": "phase10i-session-secret-for-tests-only-123456",
        "auth_cookie_secure": False,
        "auth_approver_roles": "approver",
        "auth_admin_roles": "admin",
        "target_execution_enabled": False,
        "allow_app_migrations": False,
    }
    values.update(overrides)
    return Settings(**values)


def _client(settings: Settings) -> TestClient:
    app = create_app(settings)

    @app.get("/__phase10i_test__/session/{role}")
    def install_session(role: str, request: Request) -> dict[str, bool]:
        request.session["user"] = {"identity": f"{role}@example.test", "roles": [role]}
        request.session["csrf_token"] = "phase10i-csrf"
        return {"ok": True}

    return TestClient(app)


def test_execution_route_requires_oidc_approver_and_csrf() -> None:
    client = _client(_settings(target_execution_enabled=True))
    route = "/api/v1/workflows/phase10i-workflow/target-execution"

    unauthenticated = client.post(route)
    assert unauthenticated.status_code == 401
    client.get("/__phase10i_test__/session/engineer")
    engineer = client.post(route, headers={"x-csrf-token": "phase10i-csrf"})
    assert engineer.status_code == 403
    client.get("/__phase10i_test__/session/approver")
    csrf_missing = client.post(route)
    assert csrf_missing.status_code == 403


def test_disabled_execution_is_rejected_before_any_execution_runtime_is_used() -> None:
    client = _client(_settings(target_execution_enabled=False, allow_app_migrations=False))
    client.get("/__phase10i_test__/session/approver")

    response = client.post(
        "/api/v1/workflows/phase10i-workflow/target-execution",
        headers={"x-csrf-token": "phase10i-csrf"},
    )

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "target_execution_disabled"
    assert "execution_performed" not in response.json()


def test_execution_request_has_no_client_authoritative_body() -> None:
    client = _client(_settings(target_execution_enabled=True))
    client.get("/__phase10i_test__/session/approver")

    response = client.post(
        "/api/v1/workflows/phase10i-workflow/target-execution",
        headers={"x-csrf-token": "phase10i-csrf"},
        json={
            "target_url": "postgresql://untrusted.invalid/db",
            "sql": "DROP TABLE bookstore.users",
            "approval": True,
            "target_identity": "client-chosen",
        },
    )

    assert response.status_code in {400, 409, 422, 503}
    assert "untrusted.invalid" not in response.text
    assert "DROP TABLE" not in response.text
    assert "client-chosen" not in response.text


def test_approver_and_admin_requests_fail_closed_without_server_runtime() -> None:
    client = _client(_settings(target_execution_enabled=True))
    for role in ("approver", "admin"):
        client.get(f"/__phase10i_test__/session/{role}")
        response = client.post(
            "/api/v1/workflows/phase10i-workflow/target-execution",
            headers={"x-csrf-token": "phase10i-csrf"},
        )
        assert response.status_code == 503
        assert response.json()["detail"]["error"] == "target_execution_unconfigured"


def test_disabled_service_does_not_resolve_runtime_or_open_target() -> None:
    class UnusedRuntime:
        def __getattribute__(self, _name: str) -> object:
            raise AssertionError("disabled execution touched its runtime")

    settings = _settings(target_execution_enabled=False)
    principal = AuthenticatedPrincipal("approver@example.test", "oidc", roles=("approver",))
    with pytest.raises(ControlledExecutionError, match="target_execution_disabled"):
        execute_approved_workflow(settings, "synthetic-workflow", principal, UnusedRuntime())


def test_non_oidc_principal_cannot_authorize_execution() -> None:
    settings = _settings(target_execution_enabled=True)
    principal = AuthenticatedPrincipal("approver@example.test", "demo", roles=("approver",))
    with pytest.raises(ControlledExecutionError, match="authentication_required"):
        execute_approved_workflow(settings, "synthetic-workflow", principal, None)


def test_oidc_approver_cannot_execute_without_server_runtime() -> None:
    settings = _settings(target_execution_enabled=True)
    principal = AuthenticatedPrincipal("approver@example.test", "oidc", roles=("approver",))
    with pytest.raises(ControlledExecutionError, match="target_execution_unconfigured"):
        execute_approved_workflow(settings, "synthetic-workflow", principal, None)


def test_typed_operation_conversion_only_accepts_supported_safe_shapes() -> None:
    workflow = SimpleNamespace(
        report=SimpleNamespace(
            operations=[
                SimpleNamespace(
                    kind="add_column",
                    id="op_1",
                    table="products",
                    column="label",
                    data_type="text",
                    nullable=True,
                    default=None,
                    new_name=None,
                    index_columns=[],
                    destructive=False,
                ),
                SimpleNamespace(
                    kind="add_index",
                    id="op_2",
                    table="products",
                    column=None,
                    data_type=None,
                    nullable=None,
                    default=None,
                    new_name=None,
                    index_columns=["label"],
                    destructive=False,
                ),
            ]
        )
    )

    assert _typed_operations(workflow) == [
        {"kind": "add_column", "table": "products", "column": "label", "data_type": "TEXT"},
        {"kind": "add_index", "table": "products", "index_name": "sp_op_2", "columns": ["label"]},
    ]


@pytest.mark.parametrize(
    "operation",
    [
        {"kind": "destructive", "destructive": True},
        {"kind": "add_constraint", "destructive": False},
        {"kind": "add_column", "column": "value", "data_type": "text", "default": "x"},
        {"kind": "add_column", "column": "value", "data_type": "text", "nullable": False},
    ],
)
def test_typed_operation_conversion_rejects_unapproved_or_lossy_operations(
    operation: dict[str, object],
) -> None:
    complete = {
        "id": "op_unsafe",
        "table": "products",
        "column": None,
        "data_type": None,
        "nullable": None,
        "default": None,
        "new_name": None,
        "index_columns": [],
        "destructive": False,
    }
    complete.update(operation)
    workflow = SimpleNamespace(report=SimpleNamespace(operations=[SimpleNamespace(**complete)]))

    with pytest.raises(ControlledExecutionError, match="unsupported_migration_operation"):
        _typed_operations(workflow)


def test_execution_endpoint_rejects_app_demo_and_sandbox_aliases() -> None:
    from sqlalchemy import create_engine

    settings = _settings(
        app_database_url="postgresql+psycopg://app@127.0.0.1:58868/schemapilot_phase10i",
        demo_database_url=None,
        sandbox_database_url=None,
    )
    engine = create_engine(
        "postgresql+psycopg://schemapilot_target_execution:synthetic@127.0.0.1:58868/"
        "schemapilot_phase10i"
    )
    try:
        with pytest.raises(
            ControlledExecutionError, match="target_execution_configuration_invalid"
        ):
            _validate_execution_endpoint(
                settings,
                engine,
                "schemapilot_phase10i",
                expected_host="localhost",
                expected_port=58868,
            )
    finally:
        engine.dispose()


def test_backup_artifact_manifest_and_checksum_are_bound(tmp_path) -> None:
    archive = tmp_path / "archive.dump"
    archive.write_bytes(b"synthetic PostgreSQL custom archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (tmp_path / "archive.sha256").write_text(f"{digest}  archive.dump\n", encoding="ascii")
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "backup_id": "phase10i-test-backup",
                "target": {
                    "identity_reference": "target_phase10i_test_reference",
                    "database_name": "schemapilot_phase10i",
                },
                "baseline": {
                    "schema_fingerprint": "sha256:" + "a" * 64,
                    "data_fingerprint": "sha256:" + "b" * 64,
                },
                "archive": {
                    "sha256": "sha256:" + digest,
                    "size_bytes": archive.stat().st_size,
                    "format": "postgresql-custom",
                },
                "completion_status": "verified",
                "restore_verification": "verified",
            }
        ),
        encoding="utf-8",
    )
    target = SimpleNamespace(
        target_reference="target_phase10i_test_reference",
        database_name="schemapilot_phase10i",
        baseline_schema_fingerprint="sha256:" + "a" * 64,
        baseline_data_fingerprint="sha256:" + "b" * 64,
    )

    verified = _verify_backup(tmp_path, target)

    assert verified["checksum"] == "sha256:" + digest
    assert verified["backup_id"] == "phase10i-test-backup"


def test_backup_artifact_with_mismatched_target_reference_is_rejected(tmp_path) -> None:
    archive = tmp_path / "archive.dump"
    archive.write_bytes(b"synthetic PostgreSQL custom archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (tmp_path / "archive.sha256").write_text(f"{digest}  archive.dump\n", encoding="ascii")
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "backup_id": "phase10i-test-backup",
                "target": {
                    "identity_reference": "target_wrong_reference",
                    "database_name": "schemapilot_phase10i",
                },
                "baseline": {
                    "schema_fingerprint": "sha256:" + "a" * 64,
                    "data_fingerprint": "sha256:" + "b" * 64,
                },
                "archive": {
                    "sha256": "sha256:" + digest,
                    "size_bytes": archive.stat().st_size,
                    "format": "postgresql-custom",
                },
                "completion_status": "verified",
                "restore_verification": "verified",
            }
        ),
        encoding="utf-8",
    )
    target = SimpleNamespace(
        target_reference="target_phase10i_test_reference",
        database_name="schemapilot_phase10i",
        baseline_schema_fingerprint="sha256:" + "a" * 64,
        baseline_data_fingerprint="sha256:" + "b" * 64,
    )

    with pytest.raises(ControlledExecutionError, match="backup_verification_failed"):
        _verify_backup(tmp_path, target)


def test_inspect_bookstore_ownership_for_execution_uses_engine_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Execution-path ownership hook inspects via engine; no live PG required."""

    from unittest.mock import MagicMock

    from app.services import target_execution_ownership as ownership_mod

    ready = ownership_mod.BookstoreOwnershipReadiness(status="ready", detail=None)
    connection = MagicMock()
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = connection
    engine.connect.return_value.__exit__.return_value = None

    monkeypatch.setattr(
        "app.services.target_execution_service.inspect_bookstore_ownership_readiness",
        lambda _conn: ready,
    )

    result = _inspect_bookstore_ownership_for_execution(engine)
    assert result.status == "ready"
    engine.connect.assert_called_once()


def test_inspect_bookstore_ownership_for_execution_fails_closed_on_error() -> None:
    from unittest.mock import MagicMock

    engine = MagicMock()
    engine.connect.side_effect = RuntimeError("refused")

    result = _inspect_bookstore_ownership_for_execution(engine)
    assert result.status == "not_ready"
    assert result.detail is not None
    assert "inspection failed" in result.detail
