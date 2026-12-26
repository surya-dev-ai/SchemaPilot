"""Live, read-only verification against only the dedicated Phase 8B target."""

import pytest
from app.core.config import get_settings
from app.main import create_app
from app.services.target_inspector import inspect_target, validate_target_configuration
from fastapi import Request
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration


def test_dedicated_target_identity_schema_and_read_only_counts_are_stable() -> None:
    settings = get_settings()
    config = validate_target_configuration(settings)
    assert config.database_name == "schemapilot_target"
    assert config.username == "schemapilot_target_inspector"
    assert config.host in {"127.0.0.1", "localhost", "::1"}
    assert config.port == 5436

    before = inspect_target(settings)
    after = inspect_target(settings)

    assert before["verified"] is True
    assert before["logical_target_name"] == "schemapilot_target"
    assert before["database_name"] == "schemapilot_target"
    assert before["inspector_role"] == "schemapilot_target_inspector"
    assert before["inspection_read_only"] is True
    assert before["migration_execution_authorized"] is False
    assert str(before["postgresql_version"]).startswith("16.")
    assert {table.name for table in before["schema"].tables} >= {
        "users",
        "orders",
        "products",
        "order_items",
    }
    assert before["row_counts"] == after["row_counts"]
    assert before["schema"].fingerprint == after["schema"].fingerprint
    privileges = before["privileges"]
    assert privileges["database_connect"] is True
    assert privileges["schema_usage"] is True
    assert privileges["select_all"] is True
    assert privileges["writes_denied"] is True
    assert privileges["schema_create_denied"] is True
    assert privileges["database_create_denied"] is True
    assert privileges["superuser"] is False
    assert privileges["createdb"] is False
    assert privileges["createrole"] is False
    assert privileges["bypassrls"] is False
    assert privileges["owns_tables"] is False
    assert "installation_uuid" not in str(before)
    assert settings.target_execution_enabled is False
    assert settings.allow_app_migrations is False


def test_live_inspection_api_uses_server_side_target_and_synthetic_admin() -> None:
    settings = get_settings().model_copy(
        update={
            "auth_required": True,
            "authentication_available": True,
            "oidc_metadata_url": "https://idp.example.test/.well-known/openid-configuration",
            "oidc_client_id": "isolated-test-client",
            "oidc_client_secret": "isolated-test-secret",
            "oidc_redirect_uri": "http://localhost:8000/api/v1/auth/callback",
            "auth_session_secret": "isolated-test-session-secret-that-is-long-enough",
            "auth_cookie_secure": False,
        }
    )
    app = create_app(settings)

    @app.get("/__test__/session/admin")
    def create_synthetic_session(request: Request):
        request.session["user"] = {"identity": "synthetic-admin", "roles": ["admin"]}
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/__test__/session/admin").status_code == 200
    response = client.get("/api/v1/target/inspection")
    assert response.status_code == 200
    result = response.json()
    assert result["verified"] is True
    assert result["inspector_role"] == "schemapilot_target_inspector"
    assert result["migration_execution_authorized"] is False
    assert "installation_uuid" not in response.text
    assert "target_inspector_password" not in response.text
